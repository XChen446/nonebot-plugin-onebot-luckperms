param(
 [string]$CacheRoot='',
 [string]$OldCache='',
 [string]$LatestCache='',
 [string]$OutputDirectory='',
 [string]$SourceSha='',
 [string]$PythonCommand='python'
)
$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot -Parent
if(!$OutputDirectory){$OutputDirectory=Join-Path $root 'java-editor-bridge/target/release-assets'}
$argsForPrepare=@((Join-Path $PSScriptRoot 'prepare-test-bridges.py'),'--output',$OutputDirectory)
if($CacheRoot){$argsForPrepare+=@('--cache-root',$CacheRoot)}
if($OldCache){$argsForPrepare+=@('--old-cache',$OldCache)}
if($LatestCache){$argsForPrepare+=@('--latest-cache',$LatestCache)}
if($SourceSha){$argsForPrepare+=@('--source-sha',$SourceSha)}
# This entry compiles both exact profiles and checks target evidence. It never
# collects old target bytes or writes into standalone/resources or a wheel.
& $PythonCommand @argsForPrepare
if($LASTEXITCODE -ne 0){throw 'Source bridge preparation failed'}
