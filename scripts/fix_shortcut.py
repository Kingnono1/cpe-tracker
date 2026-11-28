# -*- coding: utf-8 -*-
"""重新创建桌面快捷方式，指向窗口模式启动。"""
import os
import win32com.client

desktop = os.path.join(os.environ["USERPROFILE"], "Desktop")
lnk_path = os.path.join(desktop, "CPE 路测.lnk")
target = r"D:\Software\Anaconda\pythonw.exe"
workdir = r"D:\Project\Workbuddy_proj\Prj3_Tracer\cpe_tracker"
args = "-m app.desktop --window"
icon = os.path.join(workdir, "assets", "icon.ico") + ",0"

ws = win32com.client.Dispatch("WScript.Shell")
sc = ws.CreateShortcut(lnk_path)
sc.TargetPath = target
sc.Arguments = args
sc.WorkingDirectory = workdir
sc.Description = "CPE Tracker (UI)"
sc.IconLocation = icon
sc.Save()
print("OK: shortcut ->", lnk_path)
print("  target:", target)
print("  args  :", args)
print("  workdir:", workdir)
