# Project Layout

```
main.py                    # Decky entry point (Plugin class)
backend/
  cast_transport.py        # CASTv2 framing + ping/ack + JSON dispatch
  cast_session.py          # high-level session / load / play / stop
  cast_discovery.py        # mDNS discovery of receivers
  stream_server.py         # threaded HTTP server for /live (ffmpeg pipeline)
src/
  index.tsx                # React frontend (Decky UI)
  types.d.ts               # asset module declarations
plugin.json                # name, author, root flag, publish metadata
package.json               # rollup build config + npm scripts
rollup.config.js           # @decky/rollup
tsconfig.json              # strict TS, react-jsx
requirements.txt           # Python deps (flask for Decky compatibility)
build.py                   # one-shot build + test + package → dist/*.zip
tests/
  run_tests.py             # test runner (all suites, verbose)
  test_transport.py        # CASTv2 framing, ping/ack, dispatch
  test_discovery.py        # mDNS record parsing, browser lifecycle
  test_session.py          # session open/load/play/stop
  test_stream_server.py    # HTTP server, ffmpeg pipeline (mocked)
  test_integration.py      # end-to-end with a stub Decky API
.github/workflows/
  build-release.yml        # CI: build + test + release (main -> stable, feat/fix -> pre, PR -> artifact)
```
