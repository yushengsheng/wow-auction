Option Explicit
Dim appShell, fso, folder, scriptPath, executablePath
Set appShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
executablePath = fso.BuildPath(folder, "WoWAuctionAssist.exe")
scriptPath = fso.BuildPath(folder, "main.py")
If Not fso.FileExists(scriptPath) Then scriptPath = fso.BuildPath(folder, "desktop.py")
appShell.CurrentDirectory = folder
' A source checkout can also contain an older portable bundle.
' Never let that executable shadow the updated source beside this launcher.
If fso.FileExists(scriptPath) Then
    On Error Resume Next
    appShell.Run "pythonw.exe -B """ & scriptPath & """", 0, False
    If Err.Number <> 0 Then
        MsgBox "Cannot start the current source. Python 3 with tkinter is required: " & Err.Description, 16, "WoW Auction Assist"
        WScript.Quit 1
    End If
    On Error GoTo 0
    WScript.Quit 0
End If
If fso.FileExists(executablePath) Then
    On Error Resume Next
    appShell.Run """" & executablePath & """", 1, False
    If Err.Number <> 0 Then
        MsgBox "Cannot start WoWAuctionAssist.exe: " & Err.Description, 16, "WoW Auction Assist"
        WScript.Quit 1
    End If
    On Error GoTo 0
    WScript.Quit 0
End If
MsgBox "main.py and WoWAuctionAssist.exe are missing.", 16, "WoW Auction Assist"
WScript.Quit 1
