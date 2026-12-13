' MsgAssistant - fallback launcher (no CMD window)
'
' The desktop shortcut points directly at runtime\pythonw.exe, so this
' script is only a backup entry point.
'
' IMPORTANT: this file MUST stay pure ASCII. Windows Script Host reads .vbs
' files using the system ANSI code page, so any non-ASCII byte (Chinese
' comments or strings) is decoded as garbage and raises
' "Microsoft VBScript compilation error - Invalid character (800A0408)".
Option Explicit

Dim shell, fso, here, py, script, q

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

here = fso.GetParentFolderName(WScript.ScriptFullName)
q = Chr(34)

py = here & "\runtime\pythonw.exe"
script = here & "\server.py"

If Not fso.FileExists(py) Then
    MsgBox "Python runtime not found:" & vbCrLf & py, 16, "MsgAssistant failed to start"
    WScript.Quit 1
End If

If Not fso.FileExists(script) Then
    MsgBox "server.py not found:" & vbCrLf & script, 16, "MsgAssistant failed to start"
    WScript.Quit 1
End If

' Quote both the interpreter and the script path - the install path may contain spaces
' 0 = hidden window; False = do not wait for the process to finish
shell.Run q & py & q & " " & q & script & q, 0, False
