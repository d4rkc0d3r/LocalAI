@echo off
setlocal enabledelayedexpansion

:: Resolve script directory (works regardless of how the script is invoked)
set "SCRIPT_DIR=%~dp0"
set "WORKFLOW_DIR=%SCRIPT_DIR%pending_changes"
set "OUTPUT_FILE=%SCRIPT_DIR%changes_summary.md"

:: All workflow logic (git fetch, model selection, prompt building, the
:: llama-server --help section and the summarization query) lives in
:: pending_changes\summarize_changes.py.
::
:: Optional first argument: substring matched (case-insensitive) against the
:: server's /v1/models endpoint to select the model, e.g.
::   summarize_changes.bat qwen
:: Any extra arguments are forwarded to the script.
python "%WORKFLOW_DIR%\summarize_changes.py" %* --output "%OUTPUT_FILE%"
endlocal
