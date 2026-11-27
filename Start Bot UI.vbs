Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
python = root & "\.venv\Scripts\python.exe"
If Not fso.FileExists(python) Then python = root & "\.venv312\Scripts\python.exe"
If Not fso.FileExists(python) Then
    MsgBox "Python environment not found: .venv or .venv312", 16, "Roi Bot"
    WScript.Quit 1
End If
shell.CurrentDirectory = root
shell.Run Chr(34) & python & Chr(34) & " " & Chr(34) & root & "\bot_launcher.py" & Chr(34), 0, False
