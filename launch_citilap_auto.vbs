' CitiLap Auto — Native Windows Desktop Launcher (Zero Console Window)
Dim fso, shell, repoDir, bridgeDir, pythonwPath
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

repoDir = fso.GetParentFolderName(WScript.ScriptFullName)
bridgeDir = repoDir & "\bridge"
pythonwPath = bridgeDir & "\.venv\Scripts\pythonw.exe"

If Not fso.FileExists(pythonwPath) Then
    MsgBox "Khong tim thay moi truong Python tai: " & pythonwPath & vbCrLf & "Hay chay 'uv sync' trong thu muc bridge truoc.", 16, "CitiLap Auto"
    WScript.Quit 1
End If

shell.CurrentDirectory = bridgeDir
' Use 1 (SW_SHOWNORMAL): pythonw.exe already has no console, and 0 (SW_HIDE) would hide the app window!
shell.Run """" & pythonwPath & """ -m app.desktop", 1, False
