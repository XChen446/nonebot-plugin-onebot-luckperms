param(
 [string]$OldCache='D:\.cache\oblp-editor',
 [string]$LatestCache='D:\.cache\oblp-latest'
)
$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot -Parent
$resource=Join-Path $root 'nonebot_plugin_onebot_luckperms/standalone/resources'
New-Item -ItemType Directory -Force $resource | Out-Null
$profiles=[ordered]@{}
foreach($version in @('5.5.15','5.5.93')){
 $cache=if($version -eq '5.5.15'){$OldCache}else{$LatestCache}
 & (Join-Path $root 'java-editor-bridge/build.ps1') -LpVersion $version -LpCache $cache
 if($LASTEXITCODE -ne 0){throw "Bridge build failed for $version"}
 $source=Join-Path $root "java-editor-bridge/target/lp-$version/editor-bridge-1.0.0-lp-$version.jar"
 $name="editor-bridge-lp-$version.jar"
 Copy-Item -LiteralPath $source -Destination (Join-Path $resource $name)
 $profiles[$version]=@{file=$name;sha256=(Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash.ToLowerInvariant()}
}
@{schema=1;profiles=$profiles}|ConvertTo-Json -Depth 4|Set-Content -LiteralPath (Join-Path $resource 'bridges.json') -Encoding utf8NoBOM
Write-Host 'Prepared only plugin-owned bridge resources; no official Standalone or REST Jar bundled.'
