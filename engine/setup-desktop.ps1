param(
    [string]$Workspace,
    [string[]]$Agent
)

$ErrorActionPreference = 'Stop'

function Select-DesktopSetup {
    param([string]$DefaultWorkspace)

    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.Application]::EnableVisualStyles()
    $dialog = New-Object System.Windows.Forms.Form
    $dialog.Text = 'Install AI WorkSpace'
    $dialog.ClientSize = New-Object System.Drawing.Size(470, 275)
    $dialog.FormBorderStyle = 'FixedDialog'
    $dialog.StartPosition = 'CenterScreen'
    $dialog.MaximizeBox = $false

    $choices = New-Object System.Windows.Forms.CheckedListBox
    $choices.SetBounds(16, 36, 438, 112)
    $choices.CheckOnClick = $true
    $names = [ordered]@{
        'Codex' = 'codex'
        'Claude Code' = 'claude'
        'Claude Desktop' = 'claude-desktop'
        'WorkBuddy' = 'workbuddy'
        'Doubao Work' = 'doubao'
        'DeepSeek Harness' = 'dsh'
    }
    $choices.Items.AddRange([object[]]@($names.Keys))

    $agentLabel = New-Object System.Windows.Forms.Label
    $agentLabel.Text = 'Select the desktop clients to configure.'
    $agentLabel.SetBounds(16, 14, 438, 18)

    $folderLabel = New-Object System.Windows.Forms.Label
    $folderLabel.Text = 'Workspace folder'
    $folderLabel.SetBounds(16, 156, 342, 18)

    $folder = New-Object System.Windows.Forms.TextBox
    $folder.Text = $DefaultWorkspace
    $folder.SetBounds(16, 178, 342, 26)

    $browse = New-Object System.Windows.Forms.Button
    $browse.Text = 'Browse...'
    $browse.SetBounds(368, 177, 86, 26)
    $browse.Add_Click({
        $picker = New-Object System.Windows.Forms.FolderBrowserDialog
        try {
            $picker.SelectedPath = $folder.Text
            if ($picker.ShowDialog($dialog) -eq 'OK') {
                $folder.Text = $picker.SelectedPath
            }
        } finally {
            $picker.Dispose()
        }
    })

    $install = New-Object System.Windows.Forms.Button
    $install.Text = 'Install'
    $install.SetBounds(264, 225, 86, 30)
    $install.Add_Click({
        if ($choices.CheckedItems.Count -eq 0 -or [string]::IsNullOrWhiteSpace($folder.Text)) {
            [void][System.Windows.Forms.MessageBox]::Show($dialog, 'Select a client and a workspace folder.')
        } else {
            $dialog.DialogResult = 'OK'
        }
    })

    $cancel = New-Object System.Windows.Forms.Button
    $cancel.Text = 'Cancel'
    $cancel.SetBounds(368, 225, 86, 30)
    $cancel.DialogResult = 'Cancel'
    $dialog.AcceptButton = $install
    $dialog.CancelButton = $cancel
    $dialog.Controls.AddRange(@($agentLabel, $choices, $folderLabel, $folder, $browse, $install, $cancel))

    try {
        if ($dialog.ShowDialog() -eq 'OK') {
            return @{
                Workspace = $folder.Text
                Agent = ($choices.CheckedItems | ForEach-Object { $names[[string]$_] }) -join ','
            }
        }
    } finally {
        $dialog.Dispose()
    }
}

function Ensure-Uv {
    if (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue) {
        return
    }
    $bin = Join-Path $env:USERPROFILE '.local\bin'
    $uv = Join-Path $bin 'uv.exe'
    if (Test-Path -LiteralPath $uv -PathType Leaf) {
        return
    }

    # Checksums from the immutable Astral uv 0.8.22 release.
    $architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
    switch ($architecture.ToString()) {
        'X64' {
            $target = 'x86_64-pc-windows-msvc'
            $hash = '5049375aa2a5162f132b2c1cb992e25d42d47d934cab8c174dbe6f60973dcc12'
        }
        'Arm64' {
            $target = 'aarch64-pc-windows-msvc'
            $hash = 'dbb3a5bd06d20c9ab8bb9a79c7c4fb5832ca1c7ba5f231a020bc92e5a3c6dcf4'
        }
        default { throw "Unsupported Windows architecture: $architecture" }
    }

    Write-Host 'Downloading uv 0.8.22...'
    $stage = Join-Path ([System.IO.Path]::GetTempPath()) ("aiws-uv-" + [guid]::NewGuid())
    [void][System.IO.Directory]::CreateDirectory($stage)
    try {
        $archive = Join-Path $stage 'uv.zip'
        $url = "https://github.com/astral-sh/uv/releases/download/0.8.22/uv-$target.zip"
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $archive
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $hash) {
            throw 'uv download checksum did not match.'
        }
        $payload = Join-Path $stage 'payload'
        Expand-Archive -LiteralPath $archive -DestinationPath $payload
        [void][System.IO.Directory]::CreateDirectory($bin)
        if (-not (Test-Path -LiteralPath $uv -PathType Leaf)) {
            Move-Item -LiteralPath (Join-Path $payload 'uv.exe') -Destination $uv
        }
    } finally {
        Remove-Item -LiteralPath $stage -Recurse -Force
    }
}

try {
    if (-not $Workspace) {
        $Workspace = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) 'Workspace'
    }
    if (-not $Agent) {
        $selection = Select-DesktopSetup $Workspace
        if ($null -eq $selection) {
            exit 0
        }
        $Workspace = $selection.Workspace
        $Agent = $selection.Agent
    }
    Ensure-Uv
    $agentList = ($Agent | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ }) -join ','
    & (Join-Path (Split-Path -Parent $PSScriptRoot) 'install.ps1') -Workspace $Workspace -Agent $agentList
    exit $LASTEXITCODE
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
