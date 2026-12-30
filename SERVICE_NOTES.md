# Calculation service - start notes

Port: 8002. All commands are for PowerShell.

## Local

Folder: `D:\Projects\calculation_service`

Start:

```powershell
Set-Location D:\Projects\calculation_service
.\venv\Scripts\python -m uvicorn app.main:app --port 8002
```

Keep the window open. Stop with Ctrl+C.

First time only (or if `venv` is missing):

```powershell
python -m venv venv
.\venv\Scripts\python -m pip install -r requirements.txt
```

## Live (server)

Folder: `D:\plannerFD\calculation_service`
Runs as the Windows service `CalculationService` (NSSM). It starts by itself with Windows.
Open PowerShell as Administrator.

```powershell
Start-Service CalculationService
Stop-Service CalculationService
Restart-Service CalculationService
Get-Service CalculationService
```

After copying new code, restart the service.
Do not copy the local `venv` to the server. If `requirements.txt` changed, run on the server:

```powershell
Set-Location D:\plannerFD\calculation_service
.\venv\Scripts\python -m pip install -r requirements.txt
```

## Check it is running (local or live)

```powershell
Invoke-RestMethod http://127.0.0.1:8002/health
```

It should show status `ok`.

## Port 8002 already in use

See which program is using it:

```powershell
Get-NetTCPConnection -LocalPort 8002 -State Listen | ForEach-Object { Get-Process -Id $_.OwningProcess }
```

On the server, do not kill the process: Windows starts it again. Use `Stop-Service CalculationService`.
