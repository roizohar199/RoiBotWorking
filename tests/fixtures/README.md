`one_second_triangles.npz` retains only pixels matching the two signal colour ranges from a captured one-second chart. Other pixels are blanked. Numeric quote labels, account information and the rest of the chart image are excluded.

The fixture supports raster-detection and startup/history regression tests. It is not a live feed or a trading-performance dataset.

The additional desktop captures below are optional local fixtures. Tests that require them skip when the corresponding capture is absent.

`ob_long_circle.npz` stores the user-supplied cropped chart screenshot from the
2026-11-09 OB investigation, in BGRA format. It contains the visible cyan LONG
disk and surrounding chart annotations, with no account pane or identifiers.
The regression checks detection at (250, 161) using the calibrated triangle
BUY colour. The disk already passed the detector; the failure was scanning
Chart #4 instead of the OB indicator on Chart #1.
# Triangle live-panel screenshot

`triangle_panel_extended_ticker.npz` contains only the 168 x 90 pixel optical panel cropped from the user's triangle screenshot. Its frame and checksum are valid, but the old Pine transport sent an extended 57-character ticker ID, so the receiver must reject it. No account identity, broker panel or surrounding chart is included. The regression accompanies canonical `ticker.standard(syminfo.tickerid)` encoding in both supplied Pine sources.

# OB panel behind candles

`ob_panel_candles_occluded.npz` contains a small BGRA crop of the actual OB table with price candles drawn over its frame and data cells. It excludes the account pane and identifiers. The receiver must continue to reject this damaged packet. Both current Pine declarations set `behind_chart=false`; source-integrity tests allow only this display argument in addition to the optical transport, while preserving the original strategy rules.

`ob_panel_execution_marks_occluded.npz` captures historical TradingView execution arrows covering the OB panel after the candle-layer correction. `ob_panel_foreground.npz` captures the same live source after foreground rendering and disabling Execution marks in the chart's Trading settings. Both contain only the framed optical area and a small margin, without account identifiers. Tests reject the obstructed frame and validate the corrected source, exact ticker, interval and realtime flags using its captured heartbeat.

`ob_panel_crosshair.npz` is an actual OB panel intersected by a one-pixel TradingView crosshair. The nine-sample cell quorum must recover the exact checksum-valid packet without inventing bits. Synthetic tests sweep every horizontal/vertical single-pixel crossing and separately reject broader coverage or a changed payload with a mismatched checksum.
