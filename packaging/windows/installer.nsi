; AI 中控台 Windows 安装程序（每个用户单独安装，不需要管理员权限）
; 由 packaging/build.sh 调用：makensis -DVERSION=… -DSRC=<已准备好的目录> -DOUTFILE=… installer.nsi
Unicode true
!include "MUI2.nsh"

!define APP "AI 中控台"
!define EXE "AgentCenter.exe"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\AgentCenter"

Name "${APP}"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\AgentCenter"
InstallDirRegKey HKCU "Software\AgentCenter" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=2052 "ProductName" "${APP}"
VIAddVersionKey /LANG=2052 "FileDescription" "${APP} 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "LegalCopyright" ""

!define MUI_ABORTWARNING
!define MUI_COMPONENTSPAGE_NODESC
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "现在启动 ${APP}"
!define MUI_FINISHPAGE_RUN_FUNCTION StartNow
!define MUI_FINISHPAGE_SHOWREADME "$APPDATA\AgentCenter"
!define MUI_FINISHPAGE_SHOWREADME_TEXT "打开配置目录（放 config.json 和 ca.crt）"
!define MUI_FINISHPAGE_SHOWREADME_NOTCHECKED
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

; 正在运行时先问，再结束它（连同它开的 Agent 进程）
!macro STOP_RUNNING un
Function ${un}StopRunning
  nsExec::Exec 'cmd /c tasklist /NH /FI "IMAGENAME eq ${EXE}" | find /I "${EXE}"'
  Pop $0
  StrCmp $0 "0" 0 done
  MessageBox MB_OKCANCEL|MB_ICONEXCLAMATION "${APP} 正在运行。继续会关闭它，正在进行的任务会被中断。" /SD IDOK IDOK kill
  Abort
  kill:
  nsExec::Exec 'taskkill /F /T /IM ${EXE}'
  Pop $0
  Sleep 1000
  done:
FunctionEnd
!macroend
!insertmacro STOP_RUNNING ""
!insertmacro STOP_RUNNING "un."

Function StartNow
  ExecShell "" "$SMPROGRAMS\${APP}\${APP}.lnk"
FunctionEnd

Section "${APP}（必选）" SecMain
  SectionIn RO
  Call StopRunning
  RMDir /r "$INSTDIR\app"
  RMDir /r "$INSTDIR\python"
  SetOutPath "$INSTDIR"
  File /r "${SRC}\*.*"
  CreateDirectory "$APPDATA\AgentCenter"
  WriteUninstaller "$INSTDIR\uninstall.exe"

  ; 运行时窗口最小化；关掉这个窗口就是退出
  RMDir /r "$SMPROGRAMS\${APP}"
  CreateDirectory "$SMPROGRAMS\${APP}"
  CreateShortCut "$SMPROGRAMS\${APP}\${APP}.lnk" "$INSTDIR\python\${EXE}" '-I "$INSTDIR\app\center.py" --open' "$INSTDIR\python\${EXE}" 0 SW_SHOWMINIMIZED "" "启动并打开 ${APP}；已在运行时只打开页面"
  CreateShortCut "$SMPROGRAMS\${APP}\配置目录.lnk" "$APPDATA\AgentCenter"
  CreateShortCut "$SMPROGRAMS\${APP}\卸载 ${APP}.lnk" "$INSTDIR\uninstall.exe"
  Delete "$SMSTARTUP\${APP}.lnk"

  WriteRegStr HKCU "Software\AgentCenter" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "${APP}"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\python\${EXE}"
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "EstimatedSize" ${SIZE_KB}
SectionEnd

Section "登录 Windows 时自动在后台启动" SecAuto
  CreateShortCut "$SMSTARTUP\${APP}.lnk" "$INSTDIR\python\${EXE}" '-I "$INSTDIR\app\center.py"' "$INSTDIR\python\${EXE}" 0 SW_SHOWMINIMIZED
SectionEnd

Section "Uninstall"
  Call un.StopRunning
  Delete "$SMSTARTUP\${APP}.lnk"
  RMDir /r "$SMPROGRAMS\${APP}"
  RMDir /r "$INSTDIR\app"
  RMDir /r "$INSTDIR\python"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${UNINST_KEY}"
  DeleteRegKey HKCU "Software\AgentCenter"
  MessageBox MB_YESNO|MB_DEFBUTTON2 "同时删除配置和附件（$APPDATA\AgentCenter）吗？$\n选「否」保留，重新安装后接着用。" /SD IDNO IDNO keep
  RMDir /r "$APPDATA\AgentCenter"
  keep:
SectionEnd
