# Rendering library survey (2026-12-15)

Read-only survey of MMRelay's map, telemetry graph, QR, and attachment image
stack. No dependencies were changed by this survey. The table records the
pre-Cairo baseline; the separate optional Cairo candidate is not part of the
pinned stack.

## Current stack

| Concern                    | Library                                                  | Pinned     | Release    | Notes                                                                             |
| -------------------------- | -------------------------------------------------------- | ---------- | ---------- | --------------------------------------------------------------------------------- |
| Static map                 | [py-staticmaps](https://pypi.org/project/py-staticmaps/) | 0.5.0      | 2026-04-21 | OSM tiles, circles, Pillow rendering; one release after a 2021–2026 gap           |
| Geo coordinates            | [s2sphere](https://pypi.org/project/s2sphere/)           | transitive | 2017-11-16 | Used directly by map labels; upstream repo archived 2023-09-27 and pulls `future` |
| Image raster / compositing | [Pillow](https://pypi.org/project/pillow)                | 13.0.0     | 2026-10-16 | Current release; supports Python 3.12–3.15; quarterly security cadence            |
| Telemetry graphs           | [matplotlib](https://pypi.org/project/matplotlib/)       | 3.11.2     | 2026-09-11 | 3.11.x active series; cp312–cp315 wheels; pulled in at plugin import time         |
| QR codes                   | [segno](https://pypi.org/project/segno/)                 | 1.6.6      | 2025-03-12 | Pure Python, zero dependencies, ISO/IEC 18004 is stable; already lazy-imported    |
| Matrix attachments         | Pillow + mindroom-nio                                    | nio 1.4.12 | —          | PNG/JPEG encode then upload with strict E2EE metadata and room-state checks       |

## Findings by area

### Maps

- Keep py-staticmaps for now. Its maintenance is thin (single maintainer, sdist-only, 6 open issues / 2 open PRs), but the used surface is small and stable.
- Its weakest transitive dependency is s2sphere: last release 2017, archived upstream, still depends on the Python-2 `future` shim. MMRelay's direct use is limited to map labels/bounds.
- [komoot/staticmap](https://pypi.org/project/staticmap/) is quieter and has fewer features (no circles/custom objects), so it is not a replacement win. Contextily/rasterio-style basemaps are too heavy.
- Contingency if py-staticmaps or s2sphere breaks: an in-repo tile renderer (requests + Pillow + Web Mercator math), roughly 150 lines. Avoid making pycairo a required Python dependency: it requires system Cairo and headers. The separate optional Cairo candidate exercises the existing renderer while retaining Pillow fallback; qualify its Docker and native installation paths before adoption.

### Charts

- Keep matplotlib 3.11.2. pygal needs cairosvg/system cairo for PNG; plotly + kaleido requires a Chrome install; altair + vl-convert is heavier and spec-oriented for one line chart.
- A hand-drawn Pillow line chart could remove matplotlib/numpy, but would trade away labels/ticks/accessibility behavior for one simple chart. Revisit only if dependency weight becomes a real problem.
- Low-risk improvement: lazy-import matplotlib inside the telemetry command handler so startup does not pay the matplotlib/numpy import when no graph is requested.

### QR codes

- Keep segno 1.6.6: zero dependencies, pure Python, and already supports the needed error correction/scale/border PNG path.
- [qrcode](https://pypi.org/project/qrcode/) adds Pillow coupling without adding a needed capability; qrcodegen is matrix-only and would need manual PNG drawing. No change warranted.

### Matrix media

- Keep Pillow 13.0.0 + the nio upload/encryption path. Pillow's October 2026 release included security fixes, so continue regular pin refreshes.
- imageio/opencv/pillow-simd add weight without adding anything needed for PNG/JPEG encode and compositing.

## Recommendations

1. No wholesale library swap; current choices are the dependency-light, pip-installable options for this workload.
2. Evaluate the optional Cairo candidate independently. Keep Pillow fallback and do not delete the Cairo implementation while that candidate is under review; revisit unused SVG paths separately.
3. Optional startup improvement: lazy-import matplotlib in the telemetry plugin.
4. Keep Pillow on the quarterly security train; treat s2sphere and py-staticmaps as the map stack's fragility points and revisit an in-repo tile renderer if they break on a future Python.

## Sources

- [py-staticmaps on PyPI](https://pypi.org/project/py-staticmaps/) and [GitHub](https://github.com/flopp/py-staticmaps)
- [s2sphere repository archive notice](https://github.com/sidewalklabs/s2sphere)
- [Pillow releases](https://pillow.readthedocs.io/en/stable/releasenotes/index.html) and [Pillow 13.0.0 on PyPI](https://pypi.org/project/pillow)
- [matplotlib releases](https://github.com/matplotlib/matplotlib/releases)
- [segno on PyPI](https://pypi.org/project/segno/) and [GitHub](https://github.com/heuer/segno)
- [python-qrcode changelog](https://github.com/lincolnloop/python-qrcode/blob/main/CHANGES.rst)
- [kaleido on PyPI](https://pypi.org/project/kaleido/) and [vl-convert-python on PyPI](https://pypi.org/project/vl-convert-python/)
