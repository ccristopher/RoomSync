Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
repoDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = repoDir & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(pythonw) Then
  MsgBox "RoomSync Python environment not found at " & pythonw, 16, "RoomSync"
  WScript.Quit 1
End If
shell.CurrentDirectory = repoDir
shell.Run """" & pythonw & """ -m roomsync.desktop", 0, False
