# Renders index.html to A_T_L_A_S_Pitch_Deck.pdf via headless Chrome.
# Re-run this after dropping new images into deck\images\.
$chrome = "C:\Program Files\Google\Chrome\Application\chrome.exe"
if (-not (Test-Path $chrome)) { $chrome = "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe" }
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$src  = Join-Path $here "index.html"
$out  = Join-Path $here "A_T_L_A_S_Pitch_Deck.pdf"
& $chrome --headless=new --disable-gpu --no-pdf-header-footer `
  --virtual-time-budget=20000 --run-all-compositor-stages-before-draw `
  --print-to-pdf="$out" "file:///$($src -replace '\\','/')"
if (Test-Path $out) { "PDF written: $out  ({0:N0} KB)" -f ((Get-Item $out).Length/1KB) }
else { "FAILED - no PDF produced" }
