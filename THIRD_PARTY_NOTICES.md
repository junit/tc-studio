# Third-party notices

## Model Context Protocol Python SDK

TC Studio depends on `mcp==2.3.0`, distributed under the MIT License.
The Web OAuth adapter in `core/extensions/oauth.py` adapts authorization-code /
PKCE request construction and SDK extension points from
[`mcp/client/auth/oauth2.py` at v2.3.0](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/client/auth/oauth2.py).
TC Studio adds identity-bound encrypted state, single-use callbacks, database
leases, fencing, absolute token expiry and its own network policy. Changes to
those SDK extension points require the synthetic OAuth regression suite.

The applicable copyright and license text are preserved in
[`LICENSES/mcp-sdk-MIT.txt`](LICENSES/mcp-sdk-MIT.txt).

## Architecture and format references

WeKnora is an architecture / product-flow reference, recorded at a fixed source
revision in [`docs/WEKNORA_SOURCE_NOTES.md`](docs/WEKNORA_SOURCE_NOTES.md). Its
Go/Vue modules are not vendored or used as runtime dependencies in TC Studio.
Agent Skills format validation follows the published specification and was
compared with `skills-ref`; that demonstration package is not vendored or
treated as a production parser dependency. See
[`docs/SKILLS_ECOSYSTEM_RESEARCH.md`](docs/SKILLS_ECOSYSTEM_RESEARCH.md).

Other installed dependencies retain the licenses distributed with their packages.

## Optional MCP time example

`examples/mcp/time-server/` prepares the official
[`mcp-server-time==2026.11.11`](https://pypi.org/project/mcp-server-time/2026.11.11/)
(MIT) and `tzlocal==5.4.5` (MIT) in a separate container. The packages are
downloaded as SHA-256-pinned wheels, not vendored into the application or
installed into its host Python environment. The example uses the existing
locked MCP SDK, Pydantic and tzdata from the selected local base image.
See [the working examples](docs/MCP_WORKING_EXAMPLES.md) for source references,
build and runtime boundaries.

## CodeMirror

Markdown editing and skill source browsing use CodeMirror 6 through
`@uiw/react-codemirror`, with the official Markdown, YAML frontmatter, search,
and language-data packages. These packages are distributed under the MIT
License; their notices are included in the installed packages. Language parsers
load from TC Studio's bundled assets. No third-party online editor or plugin
service receives skill content. See [CodeMirror](https://codemirror.net/) and
[the selected editor architecture](docs/EXTENSION_PRODUCT_REFINEMENT.md).
