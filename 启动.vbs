Set s = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
s.Run Chr(34) & fs.BuildPath(fs.GetParentFolderName(WScript.ScriptFullName), "start-preview.cmd") & Chr(34), 1, False
