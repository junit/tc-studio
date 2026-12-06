from __future__ import annotations

import os


def test_get_env_reads_only_the_canonical_namespace():
    from core.namespace import get_env

    environment = {
        "TC_STUDIO_DATA_DIR": "/var/lib/tc-studio/data",
        "TIM_DATA_DIR": "/var/lib/tim/data",
    }

    assert get_env("DATA_DIR", environ=environment) == "/var/lib/tc-studio/data"
    assert get_env("OTHER_DIR", environ={"TIM_OTHER_DIR": "legacy"}, default="default") == "default"


def test_set_default_env_writes_only_the_canonical_name(monkeypatch):
    from core.namespace import set_default_env

    monkeypatch.delenv("TC_STUDIO_APP_ENV", raising=False)
    set_default_env("APP_ENV", "development")

    assert os.environ["TC_STUDIO_APP_ENV"] == "development"
