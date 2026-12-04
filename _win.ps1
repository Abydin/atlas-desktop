# _win.ps1 -- UI Automation and screenshot engine, run by Windows PowerShell 5.1.
# Not meant to be called directly; atlas_desktop/platform/windows.py runs it
# with -File and passes the arguments as ONE base64 blob of UTF-8 JSON. No
# caller-supplied text is ever part of a command string.
#
# Usage (internal): powershell -File _win.ps1 <command> <base64-json>
# Commands: find | press | screenshot
# Always prints exactly one line of JSON (UTF-8, no BOM) to stdout.

param([string]$Command, [string]$ArgsB64)
$ErrorActionPreference = 'Stop'

function Emit($obj) {
    $json = $obj | ConvertTo-Json -Depth 8 -Compress
    $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($json)
    $out = [Console]::OpenStandardOutput()
    $out.Write($bytes, 0, $bytes.Length)
    $out.Flush()
}

# powershell.exe is not DPI aware by default, and a DPI-unaware process gets
# virtualized (scaled) UI Automation rectangles and screen captures. Become
# per-monitor aware before touching either, like the Python side does.
Add-Type -Namespace Atlas -Name Native -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v);
[StructLayout(LayoutKind.Sequential)] public struct POINT { public int x; public int y; }
[StructLayout(LayoutKind.Sequential)] public struct CURSORINFO { public int cbSize; public int flags; public IntPtr hCursor; public POINT pt; }
[DllImport("user32.dll")] public static extern bool GetCursorInfo(ref CURSORINFO ci);
[DllImport("user32.dll")] public static extern bool DrawIcon(IntPtr hdc, int x, int y, IntPtr hIcon);
'@
try { [void][Atlas.Native]::SetProcessDpiAwarenessContext([IntPtr](-4)) } catch { }

try {
    $a = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($ArgsB64)) | ConvertFrom-Json

    if ($Command -eq 'screenshot') {
        Add-Type -AssemblyName System.Drawing
        $w = [int]$a.width; $h = [int]$a.height
        $full = New-Object System.Drawing.Bitmap $w, $h
        $g = [System.Drawing.Graphics]::FromImage($full)
        $g.CopyFromScreen([int]$a.left, [int]$a.top, 0, 0, $full.Size)
        $cursorDrawn = $false
        try {
            $ci = New-Object Atlas.Native+CURSORINFO
            $ci.cbSize = [System.Runtime.InteropServices.Marshal]::SizeOf($ci)
            if ([Atlas.Native]::GetCursorInfo([ref]$ci) -and ($ci.flags -band 1)) {
                $hdc = $g.GetHdc()
                try { $cursorDrawn = [Atlas.Native]::DrawIcon($hdc, $ci.pt.x - [int]$a.left, $ci.pt.y - [int]$a.top, $ci.hCursor) }
                finally { $g.ReleaseHdc($hdc) }
            }
        } catch { }
        $g.Dispose()
        $longest = [Math]::Max($w, $h)
        $scale = [double]$a.maxSide / $longest
        $nw = [int][Math]::Round($w * $scale); $nh = [int][Math]::Round($h * $scale)
        $small = New-Object System.Drawing.Bitmap $nw, $nh
        $g2 = [System.Drawing.Graphics]::FromImage($small)
        $g2.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
        $g2.DrawImage($full, 0, 0, $nw, $nh)
        $g2.Dispose(); $full.Dispose()
        if ($a.format -eq 'png') {
            $small.Save([string]$a.out, [System.Drawing.Imaging.ImageFormat]::Png)
        } else {
            $codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object { $_.MimeType -eq 'image/jpeg' }
            $ep = New-Object System.Drawing.Imaging.EncoderParameters 1
            $ep.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter ([System.Drawing.Imaging.Encoder]::Quality), ([long]$a.quality)
            $small.Save([string]$a.out, $codec, $ep)
        }
        $small.Dispose()
        Emit @{ ok = $true; width = $nw; height = $nh; sourceWidth = $w; sourceHeight = $h; cursorDrawn = $cursorDrawn }
        exit 0
    }

    Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
    $UIA = [System.Windows.Automation.AutomationElement]

    # generic role -> UI Automation control type names
    $roleAliases = @{
        'button'      = @('Button', 'SplitButton')
        'textfield'   = @('Edit', 'Document')
        'checkbox'    = @('CheckBox')
        'radiobutton' = @('RadioButton')
        'popupbutton' = @('ComboBox')
        'combobox'    = @('ComboBox')
        'menuitem'    = @('MenuItem')
        'link'        = @('Hyperlink')
        'statictext'  = @('Text')
        'tab'         = @('TabItem')
        'row'         = @('DataItem', 'ListItem')
        'cell'        = @('DataItem')
        'slider'      = @('Slider')
        'any'         = @('Button', 'SplitButton', 'Edit', 'Document', 'CheckBox', 'RadioButton',
                          'ComboBox', 'MenuItem', 'Hyperlink', 'Text', 'TabItem', 'ListItem',
                          'DataItem', 'Slider', 'TreeItem')
    }
    $roleKey = if ($a.role) { ([string]$a.role).ToLower() } else { 'any' }
    if (-not $roleAliases.ContainsKey($roleKey)) {
        Emit @{ error = "unknown role '$($a.role)'. Known: $(($roleAliases.Keys | Sort-Object) -join ', ')" }
        exit 0
    }
    $want = @{}
    foreach ($r in $roleAliases[$roleKey]) { $want[$r] = $true }
    $namePartial = if ($a.name) { ([string]$a.name).ToLower() } else { $null }

    $hwnds = @($a.hwnds)
    if ($hwnds.Count -eq 0) { Emit @{ error = "no windows for $($a.app)" }; exit 0 }

    # cache the properties the walk reads: one round trip per element, not one per property
    $cr = New-Object System.Windows.Automation.CacheRequest
    $cr.Add($UIA::NameProperty); $cr.Add($UIA::ControlTypeProperty)
    $cr.Add($UIA::BoundingRectangleProperty); $cr.Add($UIA::IsOffscreenProperty)
    $cr.TreeScope = [System.Windows.Automation.TreeScope]::Element
    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker

    function Role($el) { ($el.Cached.ControlType.ProgrammaticName) -replace '^ControlType\.', '' }

    function Describe($el) {
        $rect = $el.Cached.BoundingRectangle
        if ($el.Cached.IsOffscreen) { return $null }
        if ([double]::IsInfinity($rect.X) -or $rect.Width -le 0 -or $rect.Height -le 0) { return $null }
        $x = [int][Math]::Round($rect.X); $y = [int][Math]::Round($rect.Y)
        $w = [int][Math]::Round($rect.Width); $h = [int][Math]::Round($rect.Height)
        [ordered]@{ role = (Role $el); name = [string]$el.Cached.Name; x = $x; y = $y; w = $w; h = $h
           cx = [int][Math]::Round($rect.X + $rect.Width / 2); cy = [int][Math]::Round($rect.Y + $rect.Height / 2) }
    }

    function Get-Value($el) {
        try {
            $p = $null
            if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$p)) {
                return [string]$p.Current.Value
            }
        } catch { }
        return ''
    }

    function Test-Match($el) {
        if (-not $want.ContainsKey((Role $el))) { return $false }
        if ($namePartial -and (([string]$el.Cached.Name).ToLower().IndexOf($namePartial) -lt 0)) { return $false }
        return $true
    }

    $script:results = New-Object System.Collections.ArrayList
    $script:matchIndex = -1
    $script:found = $null

    function Walk($el, $depth, $limit, $targetIndex) {
        if ($script:found) { return }
        if ($Command -eq 'find' -and $script:results.Count -ge $limit) { return }
        if ($depth -gt 14) { return }
        if (Test-Match $el) {
            $d = Describe $el
            if ($d) {
                if ($Command -eq 'find') {
                    $d['value'] = ''
                    $v = Get-Value $el
                    if ($v.Length -gt 4096) { $d['value'] = $v.Substring(0, 4096); $d['valueTruncated'] = $true } else { $d['value'] = $v }
                    [void]$script:results.Add($d)
                } else {
                    $script:matchIndex++
                    if ($script:matchIndex -eq $targetIndex) { $script:found = @{ el = $el; info = $d }; return }
                }
            }
        }
        try { $child = $walker.GetFirstChild($el, $cr) } catch { return }
        while ($child -ne $null) {
            Walk $child ($depth + 1) $limit $targetIndex
            if ($script:found) { return }
            if ($Command -eq 'find' -and $script:results.Count -ge $limit) { return }
            try { $child = $walker.GetNextSibling($child, $cr) } catch { break }
        }
    }

    $idx = 0
    if ($Command -eq 'find' -and $a.windowIndex -ne $null) { $idx = [int]$a.windowIndex }
    if ($Command -eq 'press') { $idx = 0 }
    if ($idx -ge $hwnds.Count) { $idx = 0 }

    # the root must be fetched while the cache request is active, or its .Cached is empty
    $act = $cr.Activate()
    $root = $UIA::FromHandle([IntPtr][int64]$hwnds[$idx])
    try {
        if ($Command -eq 'find') {
            $limit = if ($a.limit) { [int]$a.limit } else { 50 }
            Walk $root 0 $limit -1
            Emit @{ app = [string]$a.app; matches = @($script:results) }
        }
        elseif ($Command -eq 'press') {
            $target = if ($a.index) { [int]$a.index } else { 0 }
            Walk $root 0 0 $target
            if (-not $script:found) {
                Emit @{ error = "no match at index $target for role=$($a.role) name=$($a.name)" }
                exit 0
            }
            $el = $script:found.el; $info = $script:found.info
            $pat = $null
            try {
                if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat)) {
                    $pat.Invoke(); Emit @{ ok = $true; element = $info; pattern = 'Invoke' }; exit 0
                }
                if ($el.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pat)) {
                    $pat.Toggle(); Emit @{ ok = $true; element = $info; pattern = 'Toggle' }; exit 0
                }
                if ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pat)) {
                    $pat.Select(); Emit @{ ok = $true; element = $info; pattern = 'SelectionItem' }; exit 0
                }
                if ($el.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$pat)) {
                    $pat.Expand(); Emit @{ ok = $true; element = $info; pattern = 'ExpandCollapse' }; exit 0
                }
            } catch {
                Emit @{ error = "UIA action failed: $($_.Exception.Message)"; element = $info }
                exit 0
            }
            Emit @{ error = 'element supports no Invoke, Toggle, SelectionItem or ExpandCollapse pattern (use a coordinate click)'; element = $info }
        }
        else {
            Emit @{ error = "unknown command '$Command'" }
        }
    } finally { $act.Dispose() }
}
catch {
    Emit @{ error = "UIA error: $($_.Exception.Message)" }
}
