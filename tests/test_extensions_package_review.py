import copy
import hashlib
import io
from pathlib import Path
import stat
import warnings
import zipfile

import pytest

pytestmark = pytest.mark.slow

from core.extensions.bundles import (
    BundleStore, MAX_ARCHIVE, MAX_EXPANDED, MAX_MEMBER, MAX_MEMBERS, inspect_files, inspect_zip,
)
from core.extensions.store import ExtensionStore
from core.extensions import version_diff
from core.extensions.version_diff import compare_versions
from core.runtime_context import AuthScope


SKILL = b"---\nname: example\ndescription: Synthetic review package\n---\nUse approved tools only.\n"


def archive(entries, *, compression=zipfile.ZIP_STORED):
    out = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(out, "w", compression=compression) as package:
            for name, content in entries:
                package.writestr(name, content)
    return out.getvalue()


def inspect(entries, zipped):
    return inspect_zip(archive(entries)) if zipped else inspect_files(iter(entries))


@pytest.mark.parametrize("zipped", [False, True], ids=["files", "zip"])
@pytest.mark.parametrize("wrapper", ["", "example/"])
def test_root_wrapper_and_zip_share_manifest_without_running_scripts(zipped, wrapper):
    files = {"SKILL.md": SKILL, "scripts/check.py": b"raise RuntimeError('never execute')\n",
             "scripts/setup.sh": b"exit 99\n", "references/guide.md": "只读资料\n".encode(), "assets/image": b"\x00\xff"}
    manifest, normalized = inspect([(wrapper + name, value) for name, value in files.items()], zipped)
    expected, _ = inspect_files(files.items())
    assert normalized == files
    assert manifest == expected
    assert manifest["files"]["assets/image"] == {"size": 2, "sha256": hashlib.sha256(b"\x00\xff").hexdigest()}
    assert manifest["runtime"] == {"python": "controlled", "unsupported_script_types": [".sh"],
                                   "dependencies_installed": False}
    assert manifest["trust"] == "unreviewed" and manifest["validation"] == "not_run"
    assert BundleStore.fingerprint(normalized) == BundleStore.fingerprint(files)


@pytest.mark.parametrize("zipped", [False, True], ids=["files", "zip"])
@pytest.mark.parametrize("extra", [
    [("../outside", b"x")], [("/outside", b"x")], [("a/../../outside", b"x")],
    [("a\\outside", b"x")], [("C:/outside", b"x")], [("a//b", b"x")],
    [("./outside", b"x")], [("x/./y", b"x")], [("line\nbreak", b"x")],
    [("cafe\u0301.txt", b"x")], [("file/", b"data")],
    [("SKILL.md", SKILL)], [("skill.md", b"x")],
    [("assets", b"x"), ("assets/a.txt", b"y")],
    [("assets/a.txt", b"y"), ("assets", b"x")],
    [("Assets/a.txt", b"x"), ("assets/b.txt", b"y")],
    [("Assets", b"x"), ("assets/a.txt", b"y")],
    [("references/SKILL.md", SKILL)], [("references/skill.md", SKILL)],
])
def test_shared_paths_duplicates_case_and_nested_skill_attacks(zipped, extra):
    with pytest.raises(ValueError):
        inspect([("SKILL.md", SKILL), *extra], zipped)


@pytest.mark.parametrize("zipped", [False, True], ids=["files", "zip"])
@pytest.mark.parametrize("entries", [
    [], [("skill.md", SKILL)], [("wrong/SKILL.md", SKILL)],
    [("example/deeper/SKILL.md", SKILL)],
    [("example/SKILL.md", SKILL), ("other/resource", b"x")],
    [("example/SKILL.md", SKILL), ("other/SKILL.md", SKILL)],
])
def test_shared_root_and_wrapper_rules(zipped, entries):
    with pytest.raises(ValueError):
        inspect(entries, zipped)


@pytest.mark.parametrize("zipped", [False, True], ids=["files", "zip"])
@pytest.mark.parametrize("markdown", [
    b"missing frontmatter", b"\xff", b"---\nname: example\nname: duplicate\ndescription: test\n---\nbody\n",
    b"---\nname: &x example\ndescription: *x\n---\nbody\n",
    b"---\nname: Upper\ndescription: test\n---\nbody\n",
    b"---\nname: example\ndescription: test\n---\n \n",
    b"---\nname: example\ndescription: test\n---\n" + b"x" * (128 * 1024),
])
def test_shared_format_validation(zipped, markdown):
    with pytest.raises(ValueError):
        inspect([("SKILL.md", markdown)], zipped)


def test_literal_percent_paths_and_bytes_input_never_open_host_files(tmp_path):
    literal = "references/%2e%2e/%2Fhost.txt"
    manifest, files = inspect_files([("SKILL.md", SKILL), (literal, b"literal")])
    assert literal in manifest["files"] and files[literal] == b"literal"
    host = tmp_path / "host.txt"
    host.write_text("host data must not be read")
    for entry in [(str(host), b"ignored"), ("references/x", host), (Path("references/x"), b"x"),
                  ("references/x", None), ("references/x", "not bytes"), ("references/x", bytearray(b"x")),
                  ("embedded\x00path", b"x")]:
        with pytest.raises(ValueError):
            inspect_files([("SKILL.md", SKILL), entry])


def test_files_limits_do_not_inherit_compressed_archive_limit():
    block = b"x" * MAX_MEMBER
    entries = [("SKILL.md", SKILL), *((f"assets/{index}", block) for index in range(7)),
               ("assets/last", block[:-len(SKILL)])]
    manifest, _ = inspect_files(iter(entries))
    assert sum(entry["size"] for entry in manifest["files"].values()) == MAX_EXPANDED > MAX_ARCHIVE
    with pytest.raises(ValueError, match="32 MiB"):
        inspect_files([*entries, ("assets/overflow", b"x")])
    with pytest.raises(ValueError, match="4 MiB"):
        inspect_files([("SKILL.md", SKILL), ("assets/oversized", block + b"x")])
    with pytest.raises(ValueError, match="16 MiB"):
        inspect_zip(b"x" * (MAX_ARCHIVE + 1))
    with pytest.raises(ValueError, match="压缩比"):
        inspect_zip(archive([("SKILL.md", SKILL), ("assets/bomb", block)], compression=zipfile.ZIP_DEFLATED))


@pytest.mark.parametrize("zipped", [False, True], ids=["files", "zip"])
def test_shared_member_limit_counts_supplied_entries_and_stops_generator(zipped):
    entries = [("SKILL.md", SKILL), *((f"refs/{index}", b"") for index in range(MAX_MEMBERS - 1))]
    assert len(inspect(entries, zipped)[0]["files"]) == MAX_MEMBERS
    with pytest.raises(ValueError, match="512"):
        inspect([*entries, ("refs/overflow", b"")], zipped)
    if not zipped:
        def source():
            yield from entries
            yield "refs/overflow", b""
            pytest.fail("must not consume entries past the member limit")

        with pytest.raises(ValueError, match="512"):
            inspect_files(source())


def test_zip_explicit_directories_share_namespace_and_count_limit():
    entries = [("example/", b""), ("example/SKILL.md", SKILL),
               ("example/references/", b""), ("example/references/a.txt", b"text")]
    assert inspect_zip(archive(entries))[1] == {"SKILL.md": SKILL, "references/a.txt": b"text"}
    for extra in [[("example/references/", b"")], [("example/References/b.txt", b"x")], [("outside/", b"")]]:
        with pytest.raises(ValueError):
            inspect_zip(archive([*entries, *extra]))
    directories = [("SKILL.md", SKILL), *((f"dirs/{index}/", b"") for index in range(MAX_MEMBERS - 1))]
    assert inspect_zip(archive(directories))[1] == {"SKILL.md": SKILL}
    with pytest.raises(ValueError, match="512"):
        inspect_zip(archive([*directories, ("dirs/overflow/", b"")]))


@pytest.mark.parametrize("mode", [stat.S_IFLNK | 0o777, stat.S_IFIFO | 0o600, stat.S_IFCHR | 0o600])
def test_zip_links_and_special_files_remain_rejected(mode):
    entry = zipfile.ZipInfo("assets/unsafe")
    entry.create_system = 3
    entry.external_attr = mode << 16
    with pytest.raises(ValueError):
        inspect_zip(archive([("SKILL.md", SKILL), (entry, b"../../host")]))


def test_zip_rejects_nul_names_encrypted_flags_and_crc_corruption():
    raw = archive([("SKILL.md", SKILL), ("payloadX", b"data")])
    with pytest.raises(ValueError):
        inspect_zip(raw.replace(b"payloadX", b"payload\x00"))
    encrypted = bytearray(archive([("SKILL.md", SKILL)]))
    for signature, offset in [(b"PK\x03\x04", 6), (b"PK\x01\x02", 8)]:
        encrypted[encrypted.index(signature) + offset] |= 1
    with pytest.raises(ValueError):
        inspect_zip(bytes(encrypted))
    with pytest.raises(ValueError):
        inspect_zip(archive([("SKILL.md", SKILL)]).replace(b"approved", b"tampered", 1))


@pytest.fixture
def versions(tmp_path):
    store = ExtensionStore(str(tmp_path / "extensions.db"))
    scope = AuthScope("https://issuer.test", "review-tenant", "reviewer")
    asset = store.save_asset(scope, kind="skill_package", name="example", config={})
    blobs = BundleStore(tmp_path / "blobs")

    def publish(resources, *, other_asset=False):
        selected = store.save_asset(scope, kind="skill_package", name="another-example", config={}) if other_asset else asset
        manifest, files = inspect_files({"SKILL.md": SKILL, **resources}.items())
        digest = blobs.publish(files)
        current = store.get_asset(scope, selected["id"])
        return store.publish_version(scope, selected["id"], digest=digest, manifest=manifest,
                                     blob_uri="sha256:" + digest, expected_version=current["version"])

    return blobs, publish


def test_version_diff_real_store_records_statuses_hashes_unicode_and_immutable_meta(versions):
    blobs, publish = versions
    before = publish({"refs/removed.txt": b"old\n", "refs/changed.txt": "原文\n".encode()})
    after = publish({"refs/added.txt": b"new\n", "refs/changed.txt": "新文\n".encode()})
    snapshots = copy.deepcopy((before, after))
    result = compare_versions(blobs, before, after)
    rows = {row["path"]: row for row in result["files"]}
    assert result["before"] == {"id": before["id"], "digest": before["digest"]}
    assert result["after"] == {"id": after["id"], "digest": after["digest"]}
    assert result["summary"] == {"added": 1, "removed": 1, "modified": 1, "unchanged": 1}
    assert list(rows) == sorted(rows)
    changed = rows["refs/changed.txt"]
    assert "-原文\n+新文\n" in changed["diff"] and changed["omitted"] is None
    assert changed["before_size"] == len("原文\n".encode())
    assert changed["after_sha256"] == hashlib.sha256("新文\n".encode()).hexdigest()
    assert changed["diff"].startswith("--- " + before["digest"] + "/refs/changed.txt\n")
    assert rows["refs/added.txt"]["before_size"] is None and "--- /dev/null\n" in rows["refs/added.txt"]["diff"]
    assert rows["refs/removed.txt"]["after_sha256"] is None and "+++ /dev/null\n" in rows["refs/removed.txt"]["diff"]
    assert rows["SKILL.md"]["diff"] is None and rows["SKILL.md"]["status"] == "unchanged"
    assert not result["omitted"] and not result["truncated"] and result["untrusted_content"] is True
    assert result["diff_bytes"] == sum(len((row["diff"] or "").encode()) for row in rows.values())
    assert (before, after) == snapshots
    assert before["manifest"]["trust"] == "unreviewed" and after["manifest"]["validation"] == "not_run"


def test_version_diff_binary_including_utf8_nul_and_invalid_utf8(versions):
    blobs, publish = versions
    before = publish({"assets/changed": b"\xffold", "assets/removed": b"\x00old", "assets/same": b"\xff"})
    after = publish({"assets/changed": b"new text", "assets/added": b"valid\x00utf8", "assets/same": b"\xff"})
    result = compare_versions(blobs, before, after)
    for row in result["files"]:
        if row["path"].startswith("assets/"):
            assert row["binary"] is True and row["diff"] is None
            assert row["omitted"] == (None if row["status"] == "unchanged" else "binary")


@pytest.mark.parametrize("size,reason", [(MAX_MEMBER, "text_too_large"), (16 * 1024, "line_too_long")])
def test_giant_single_line_never_reaches_difflib(versions, monkeypatch, size, reason):
    blobs, publish = versions
    before = publish({"refs/large.txt": b"a" * size})
    after = publish({"refs/large.txt": b"b" * size})
    monkeypatch.setattr(version_diff.difflib, "unified_diff", lambda *a, **k: pytest.fail("oversized diff attempted"))
    row = next(row for row in compare_versions(blobs, before, after)["files"] if row["path"] == "refs/large.txt")
    assert row["binary"] is False and row["omitted"] == reason and row["diff"] is None


def test_high_complexity_diff_is_omitted_before_sequence_matching(versions, monkeypatch):
    blobs, publish = versions
    before = publish({"refs/complex.txt": b"a\n" * 600})
    after = publish({"refs/complex.txt": b"b\n" * 600})
    monkeypatch.setattr(version_diff.difflib, "unified_diff", lambda *a, **k: pytest.fail("complex diff attempted"))
    row = next(row for row in compare_versions(blobs, before, after)["files"] if row["path"] == "refs/complex.txt")
    assert row["omitted"] == "complexity_limit" and not row["truncated"]


def test_diff_bytes_are_bounded_per_file_and_in_total_at_utf8_boundaries(versions):
    blobs, publish = versions
    # 64 KiB of valid text, with bounded line count/length. Added-line prefixes
    # and headers push each complete unified diff beyond the per-file cap.
    text = ("中" * 21 + "\n").encode() * 1024
    assert len(text) == version_diff.MAX_TEXT_BYTES
    before = publish({})
    after = publish({f"refs/{index}.txt": text for index in range(4)})
    result = compare_versions(blobs, before, after)
    rows = [row for row in result["files"] if row["path"].startswith("refs/")]
    assert result["truncated"] and result["omitted"]
    assert result["diff_bytes"] <= version_diff.MAX_DIFF_BYTES
    assert sum(len((row["diff"] or "").encode()) for row in rows) == result["diff_bytes"]
    assert all(len((row["diff"] or "").encode()) <= version_diff.MAX_TEXT_BYTES for row in rows)
    assert rows[0]["omitted"] == "file_diff_limit" and rows[0]["truncated"]
    assert any(row["omitted"] == "total_diff_limit" for row in rows)
    assert all("\ufffd" not in (row["diff"] or "") for row in rows)


def test_total_matching_work_is_also_bounded_across_small_files(versions):
    blobs, publish = versions
    before = publish({f"refs/{index}": b"a\n" * 450 for index in range(5)})
    after = publish({f"refs/{index}": b"b\n" * 450 for index in range(5)})
    result = compare_versions(blobs, before, after)
    assert next(row for row in result["files"] if row["path"] == "refs/4")["omitted"] == "total_complexity_limit"
    assert result["diff_bytes"] < version_diff.MAX_DIFF_BYTES


def test_diff_without_final_newline_is_explicit(versions):
    blobs, publish = versions
    before, after = publish({"refs/file": b"old"}), publish({"refs/file": b"new"})
    row = next(row for row in compare_versions(blobs, before, after)["files"] if row["path"] == "refs/file")
    assert "-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n" in row["diff"]


def test_cross_asset_rejected_before_any_blob_read(versions, monkeypatch):
    blobs, publish = versions
    before, after = publish({}), publish({}, other_asset=True)
    monkeypatch.setattr(blobs, "read", lambda *a, **k: pytest.fail("cross-asset read attempted"))
    with pytest.raises(ValueError, match="asset_id"):
        compare_versions(blobs, before, after)
    with pytest.raises(ValueError, match="asset_id"):
        compare_versions(blobs, before, {key: value for key, value in after.items() if key != "asset_id"})


@pytest.mark.parametrize("target", ["unchanged", "modified", "removed", "added", "omitted"])
def test_every_referenced_blob_is_verified_even_if_diff_omitted(versions, target):
    blobs, publish = versions
    before = publish({"refs/unchanged": b"same", "refs/modified": b"old", "refs/removed": b"old",
                      "refs/omitted": b"a" * (version_diff.MAX_TEXT_BYTES + 1)})
    after = publish({"refs/unchanged": b"same", "refs/modified": b"new", "refs/added": b"new",
                     "refs/omitted": b"b" * (version_diff.MAX_TEXT_BYTES + 1)})
    version = after if target == "added" else before
    (blobs.root / version["digest"] / "refs" / target).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="完整性"):
        compare_versions(blobs, before, after)


def test_only_related_blobs_are_read_and_same_version_is_still_verified(versions, monkeypatch):
    blobs, publish = versions
    before, after, unrelated = publish({"refs/a": b"old"}), publish({"refs/a": b"new"}), publish({"other": b"else"})
    (blobs.root / unrelated["digest"] / "other").write_bytes(b"corrupt unrelated blob")
    original = blobs.read
    reads = []

    def read(digest, manifest, path, *, limit):
        reads.append((digest, path))
        return original(digest, manifest, path, limit=limit)

    monkeypatch.setattr(blobs, "read", read)
    compare_versions(blobs, before, after)
    assert set(reads) == {(value["digest"], path) for value in (before, after) for path in value["manifest"]["files"]}
    reads.clear()
    assert compare_versions(blobs, before, before)["summary"]["unchanged"] == 2
    assert len(reads) == 2
    (blobs.root / before["digest"] / "refs/a").write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        compare_versions(blobs, before, before)


def test_legacy_duck_reader_minimal_manifest_and_per_file_hash_verification():
    old, new = b"print('old')\n", b"print('new')\n"
    old_sha, new_sha = hashlib.sha256(old).hexdigest(), hashlib.sha256(new).hexdigest()
    contents = {old_sha: old, new_sha: new}

    class Sources:
        def read(self, digest, manifest, path, *, limit=None):
            assert path == "skill.py" and limit == MAX_MEMBER
            return contents[digest]

    def version(digest, content):
        return {"id": digest[:8], "digest": digest, "asset_id": "legacy-skill",
                "manifest": {"files": {"skill.py": {"sha256": digest, "size": len(content)}}}}

    before, after = version(old_sha, old), version(new_sha, new)
    result = compare_versions(Sources(), before, after)
    assert result["before"] == {"id": old_sha[:8], "digest": old_sha}
    assert "-print('old')\n+print('new')\n" in result["files"][0]["diff"]
    contents[new_sha] = b"print('bad')\n"
    with pytest.raises(ValueError, match="完整性"):
        compare_versions(Sources(), before, after)


def test_minimal_version_meta_defaults_to_descriptor_digest(versions):
    blobs, publish = versions
    version = publish({})
    minimal = {"manifest": {"files": version["manifest"]["files"]}}
    result = compare_versions(blobs, minimal, minimal)
    assert result["before"] == {"id": version["digest"], "digest": version["digest"]}
    assert result["after"] == result["before"]


def test_same_bundle_digest_does_not_skip_changed_size_verification(versions):
    blobs, publish = versions
    before = publish({"refs/a": b"a"})
    after = copy.deepcopy(before)
    # Bundle identity commits file names and hashes; size remains independently
    # checked even when both records address the same immutable directory.
    after["manifest"]["files"]["refs/a"]["size"] = 0
    with pytest.raises(ValueError, match="完整性"):
        compare_versions(blobs, before, after)


@pytest.mark.parametrize("mutation", ["digest", "size", "sha256", "path", "uri"])
def test_invalid_version_descriptors_fail_before_read(versions, monkeypatch, mutation):
    blobs, publish = versions
    before, after = publish({}), copy.deepcopy(publish({"refs/a": b"a"}))
    if mutation == "digest":
        after["digest"] = "0" * 64
        after["blob_uri"] = "sha256:" + after["digest"]
    elif mutation == "size":
        after["manifest"]["files"]["refs/a"]["size"] = MAX_MEMBER + 1
    elif mutation == "sha256":
        after["manifest"]["files"]["refs/a"]["sha256"] = "invalid"
    elif mutation == "path":
        after["manifest"]["files"]["../host"] = after["manifest"]["files"].pop("refs/a")
    else:
        after["blob_uri"] = "file:///host"
    monkeypatch.setattr(blobs, "read", lambda *a, **k: pytest.fail("invalid descriptor read attempted"))
    with pytest.raises(ValueError):
        compare_versions(blobs, before, after)
