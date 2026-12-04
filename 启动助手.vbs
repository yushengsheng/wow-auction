Option Explicit
Dim appShell, fso, folder, scriptPath, executablePath
Set appShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
executablePath = fso.BuildPath(folder, "WoWAuctionAssist.exe")
appShell.CurrentDirectory = folder
If fso.FileExists(executablePath) Then
    appShell.Run """" & executablePath & """", 1, False
    WScript.Quit 0
End If
scriptPath = fso.BuildPath(folder, "desktop.py")
If Not fso.FileExists(scriptPath) Then
    MsgBox "desktop.py is missing.", 16, "WoW Auction Assist"
    WScript.Quit 1
End If
appShell.CurrentDirectory = folder
On Error Resume Next
appShell.Run "pythonw.exe -B """ & scriptPath & """", 0, False
If Err.Number <> 0 Then
    MsgBox "Python 3 with tkinter is required: " & Err.Description, 16, "WoW Auction Assist"
    WScript.Quit 1
End If
