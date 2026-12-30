param([int]$Number, [int]$Width, [int]$Height, [int]$LocalWidth, [int]$LocalHeight)
$ErrorActionPreference = 'Stop'
if ((Get-Process -Id $PID).SessionId -eq 0 -or ![Environment]::UserInteractive) { return }
$device = "\\.\DISPLAY$Number"
Add-Type -AssemblyName System.Windows.Forms
Add-Type -Namespace PrivyResolution -Name Native -MemberDefinition @'
[StructLayout(LayoutKind.Explicit, Size = 220)]
public struct Mode {
  [FieldOffset(68)] public short Size;
  [FieldOffset(72)] public int Fields;
  [FieldOffset(76)] public int X;
  [FieldOffset(80)] public int Y;
  [FieldOffset(84)] public int Orientation;
  [FieldOffset(168)] public int Depth;
  [FieldOffset(172)] public int Width;
  [FieldOffset(176)] public int Height;
}
[DllImport("user32.dll", CharSet = CharSet.Unicode)]
public static extern bool EnumDisplaySettingsW(string device, int index, ref Mode mode);
[DllImport("user32.dll", CharSet = CharSet.Unicode)]
public static extern int ChangeDisplaySettingsExW(string device, ref Mode mode, IntPtr window, int flags, IntPtr param);
[DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
'@
[void][PrivyResolution.Native]::SetThreadDpiAwarenessContext([IntPtr](-4))

function Read-Mode([int]$index) {
    $mode = New-Object PrivyResolution.Native+Mode
    $mode.Size = 220
    if ([PrivyResolution.Native]::EnumDisplaySettingsW($device, $index, [ref]$mode)) { $mode }
}
function Get-Sizes($original) {
    for ($i = 0; $null -ne ($mode = Read-Mode $i); $i++) {
        if ($mode.Depth -eq $original.Depth -and $mode.Orientation -eq $original.Orientation) {
            "$($mode.Width) x $($mode.Height)"
        }
    }
}
function Set-Size($mode, [int]$flags) {
    $mode.Fields = 0x180000 # DM_PELSWIDTH | DM_PELSHEIGHT; never update the registry
    [PrivyResolution.Native]::ChangeDisplaySettingsExW($device, [ref]$mode, [IntPtr]::Zero, $flags, [IntPtr]::Zero)
}
function Test-Size($mode, $expected) {
    $null -ne $mode -and $mode.Width -eq $expected.Width -and $mode.Height -eq $expected.Height -and
        $mode.Orientation -eq $expected.Orientation -and $mode.Depth -eq $expected.Depth
}
function Restore-Size {
    if ($state.pending -and (Test-Size (Read-Mode -1) $state.pending)) {
        if ((Set-Size $original 0) -ne 0 -or !(Test-Size (Read-Mode -1) $original)) {
            throw 'Windows could not restore the previous resolution. Check Display settings.'
        }
    }
    $state.pending = $null
}

$original = Read-Mode -1
if (!$original -or $original.Width -ne $Width -or $original.Height -ne $Height) { return }
$screens = @([Windows.Forms.Screen]::AllScreens | Where-Object DeviceName -eq $device)
if ($screens.Count -ne 1) { return }
$guard = [Threading.Mutex]::new($false, "Local\PrivyResolution$Number")
if (!$guard.WaitOne(0)) { $guard.Dispose(); return }
$form = New-Object Windows.Forms.Form
$timer = New-Object Windows.Forms.Timer
$state = @{ pending = $null; clock = [Diagnostics.Stopwatch]::StartNew() }
try {
    $sizes = @(Get-Sizes $original | Sort-Object -Unique | Sort-Object { [int]($_.Split(' ')[0]) } -Descending)
    $current = "$Width x $Height"
    $local = "$LocalWidth x $LocalHeight"
    $form.Text = "Resolution - $device"
    $form.TopMost = $true
    $form.FormBorderStyle = 'FixedDialog'
    $form.MaximizeBox = $form.MinimizeBox = $false
    $form.StartPosition = 'Manual'
    $form.ClientSize = [Drawing.Size]::new(432, 174)
    function Center-Picker($mode) {
        $form.Location = [Drawing.Point]::new(($mode.X + [Math]::Max(0, ($mode.Width - $form.Width) / 2)),
            ($mode.Y + [Math]::Max(0, ($mode.Height - $form.Height) / 2)))
    }
    Center-Picker $original
    $status = New-Object Windows.Forms.Label
    $status.SetBounds(16, 12, 400, 54)
    $status.Text = "Current: $current. Only modes reported by the Windows driver are available. Changes are not saved."
    $choice = New-Object Windows.Forms.ComboBox
    $choice.DropDownStyle = 'DropDownList'
    $choice.SetBounds(16, 70, 154, 30)
    $choice.Items.AddRange([object[]]$sizes)
    $choice.SelectedItem = $current
    $match = New-Object Windows.Forms.Button
    $match.SetBounds(178, 67, 238, 32)
    $match.Text = "Match my screen ($local)"
    $match.Enabled = $sizes -contains $local
    if (!$match.Enabled) { $status.Text += " Your screen ($local) isn't supported." }
    $match.Add_Click({ $choice.SelectedItem = $local })
    $apply = New-Object Windows.Forms.Button
    $apply.SetBounds(152, 121, 132, 36)
    $apply.Text = 'Apply'
    $apply.Enabled = $false
    $choice.Add_SelectedIndexChanged({ $apply.Enabled = $choice.SelectedItem -ne $current })
    $cancel = New-Object Windows.Forms.Button
    $cancel.SetBounds(292, 121, 124, 36)
    $cancel.Text = 'Cancel'
    $cancel.Add_Click({ $form.Close() })
    $form.CancelButton = $cancel
    $form.Controls.AddRange(@($status, $choice, $match, $apply, $cancel))
    $keep = New-Object Windows.Forms.Button
    $keep.SetBounds(16, 121, 132, 36)
    $keep.Text = 'Keep changes'
    $keep.Visible = $false
    $form.Controls.Add($keep)
    $keep.Add_Click({
        if ($state.pending -and $state.clock.Elapsed.TotalSeconds -lt 20) { $state.pending = $null }
        $form.Close()
    })
    $apply.Add_Click({
        if ($state.clock.Elapsed.TotalSeconds -ge 60) { $form.Close(); return }
        $next = Read-Mode -1
        if (!(Test-Size $next $original) -or $choice.SelectedItem -notin $sizes) {
            $status.Text = 'The display changed. Close and reopen Resolution.'
            return
        }
        $next.Width, $next.Height = $choice.SelectedItem -split ' x '
        if ((Set-Size $next 2) -ne 0 -or (Set-Size $next 0) -ne 0) {
            $status.Text = 'Windows rejected this mode. Choose another supported size.'
            return
        }
        $state.pending = $next
        $state.clock.Restart()
        $choice.Enabled = $match.Enabled = $false
        $apply.Visible = $false
        $keep.Visible = $true
        $cancel.Text = 'Revert'
        $cancel.Focus() | Out-Null
        Center-Picker (Read-Mode -1)
    })
    $timer.Interval = 250
    $timer.Add_Tick({
        $elapsed = [int][Math]::Floor($state.clock.Elapsed.TotalSeconds)
        if ($state.pending) {
            $status.Text = "Keep $($choice.SelectedItem)? Restoring $current in $(20 - $elapsed) seconds."
            if ($elapsed -ge 20) { $form.Close() }
        } elseif ($elapsed -ge 60) { $form.Close() }
    })
    $timer.Start()
    try { [void]$form.ShowDialog() } finally {
        $timer.Stop()
        try { Restore-Size } catch {
            $status.Text = $_.Exception.Message
            $keep.Visible = $false
            $cancel.Text = 'Close'
            $timer.Dispose()
            $timer = New-Object Windows.Forms.Timer
            $timer.Add_Tick({ $form.Close() })
            $timer.Interval = 10000
            $timer.Start()
            [void]$form.ShowDialog()
        }
    }
} finally {
    $timer.Dispose()
    $form.Dispose()
    $guard.ReleaseMutex()
    $guard.Dispose()
}
