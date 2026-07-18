param(
    [Parameter(Mandatory = $true)]
    [string]$LogPath,

    [Parameter(Mandatory = $true)]
    [string]$Token,

    [string]$Distro = "IMFW",

    [string]$RuntimeLogPath = ""
)

function Quote-Argument {
    param([string]$Value)

    if ($null -eq $Value) {
        return '""'
    }

    return '"' + ($Value -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}

if ([string]::IsNullOrWhiteSpace($RuntimeLogPath)) {
    $RuntimeLogPath = Join-Path (Split-Path -Parent $LogPath) "wsl_backend_runtime.log"
}

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $RuntimeLogPath) | Out-Null

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    $elevatedArguments = @(
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle", "Hidden",
        "-ExecutionPolicy", "Bypass",
        "-File", (Quote-Argument $PSCommandPath),
        "-LogPath", (Quote-Argument $LogPath),
        "-Token", (Quote-Argument $Token),
        "-Distro", (Quote-Argument $Distro),
        "-RuntimeLogPath", (Quote-Argument $RuntimeLogPath)
    ) -join " "

    $elevated = Start-Process powershell.exe `
        -Verb RunAs `
        -WindowStyle Hidden `
        -Wait `
        -PassThru `
        -ArgumentList $elevatedArguments
    exit $elevated.ExitCode
}

Start-Transcript -Path $RuntimeLogPath -Append -Force | Out-Null
try {
    $btLine = usbipd list | Select-String -Pattern 'Bluetooth' -CaseSensitive:$false | Select-Object -First 1
    if (-not $btLine) {
        Write-Error "No Bluetooth device found in usbipd list. Make sure the adapter is plugged in."
        usbipd list
        exit 1
    }

    if ($btLine.Line -match '^\s*(?<busid>\S+)\s+(?<vidpid>[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4})\s+.*Bluetooth') {
        $busid = $Matches['busid']
        $vidpid = $Matches['vidpid']
    } else {
        $parts = $btLine.Line -split '\s+', 4, 'RemoveEmptyEntries'
        $busid = $parts[0]
        $vidpid = $parts[1]
        Write-Warning "Could not parse Bluetooth line cleanly, using fallback. BUSID=$busid VIDPID=$vidpid"
    }

    Write-Host "Detected Bluetooth device: BUSID=$busid, VID:PID=$vidpid"

    Write-Host ">>> Detaching USB device..."
    usbipd detach --busid $busid 2>$null

    Write-Host ">>> Unbinding USB device..."
    usbipd unbind --busid $busid 2>$null

    Write-Host ">>> Waiting for USB device to reappear..."
    $timeout = 20
    $waited = 0
    while ($waited -lt $timeout) {
        $deviceExists = usbipd list | Select-String -Pattern "^\s*$([regex]::Escape($busid))\s+$([regex]::Escape($vidpid))"
        if ($deviceExists) {
            Write-Host ">>> Device $busid is available again."
            break
        }
        Start-Sleep -Seconds 1
        $waited++
    }

    if ($waited -ge $timeout) {
        Write-Error "Bluetooth device did not reappear after unbind."
        usbipd list
        exit 1
    }

    Write-Host ">>> Binding USB device..."
    usbipd bind --busid $busid
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Binding failed."
        usbipd list
        exit 1
    }

    Write-Host ">>> Starting WSL distro ($Distro)..."
    wsl.exe -d $Distro -u root -- true
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to start $Distro."
        wsl.exe -l -v
        exit 1
    }
    Write-Host ">>> $Distro started successfully."
    Start-Sleep -Seconds 2

    Write-Host ">>> Attaching USB device to WSL..."
    usbipd attach --wsl --busid $busid
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Attach failed."
        usbipd list
        exit 1
    }

    Write-Host ">>> Initializing Bluetooth inside WSL..."
    Start-Sleep -Seconds 5
    wsl.exe -d $Distro -u root -- lsusb
    wsl.exe -d $Distro -u root -- hciconfig hci0 up
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Could not bring up hci0. Checking available Bluetooth controllers..."
    }
    wsl.exe -d $Distro -u root -- hciconfig -a

    Write-Host ">>> Current usbipd status:"
    usbipd list

    Write-Host "log path: $LogPath"

    $linuxLogPath = "/mnt/" + $LogPath.Replace(":", "").Replace("\", "/").ToLower()

    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($linuxLogPath)) {
        Start-Sleep -Seconds 10
        throw "Failed to convert LogPath to a WSL path: $LogPath"
    }

    Write-Host ">>> starting backend agent inside WSL..."
    Start-Sleep -Seconds 10
    $wslArgumentList = @(
        "-d", $Distro,
        "-u", "root",
        "--",
        "env",
        "IMFW_USBIPD_BUSID=$busid",
        "/opt/imfw/start_ble_backend.sh",
        $Token,
        $linuxLogPath
    )

    Start-Process "wsl.exe" `
        -ArgumentList $wslArgumentList `
        -WindowStyle Hidden

    Write-Host ">>> IMFW start successful."
    Write-Host ">>> Backend log: $LogPath"
    Write-Host ">>> Runtime log: $RuntimeLogPath"
}
finally {
    Stop-Transcript | Out-Null
}