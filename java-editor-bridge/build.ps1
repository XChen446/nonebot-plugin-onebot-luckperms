param(
 [ValidateSet('5.5.15','5.5.93')][string]$LpVersion = '5.5.15',
 [string]$LpCache = '',
 [string]$OfficialLibs = '',
 [string]$IsolatedContainer = '',
 [switch]$Maven
)
$ErrorActionPreference='Stop'
# Child-process-only encoding; do not alter the caller's global environment.
$OutputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=$OutputEncoding
[Console]::InputEncoding=$OutputEncoding
$root=$PSScriptRoot
# Bind actual bytes, not cache/profile labels, before compilation and suites.
function Input-Provenance {
 $paths=@((Get-ChildItem (Join-Path $root 'src') -Recurse -File).FullName)+@((Get-ChildItem $LpCache -Recurse -File | Where-Object {$_.Extension -eq '.jar'}).FullName)
 if($OfficialLibs){$paths+=@((Get-ChildItem $OfficialLibs -File -Filter *.jar).FullName)}
 @($paths | Sort-Object -Unique | ForEach-Object {"$_=$((Get-FileHash $_ -Algorithm SHA256).Hash)"}) -join "`n"
}
function Output-Provenance {
 $paths=@((Get-ChildItem $classes -Recurse -File).FullName)+@($artifact)
 foreach($extra in @('test-classes','compile-libs')){$paths+=@((Get-ChildItem (Join-Path $target $extra) -Recurse -File).FullName)}
 if($abi -and (Test-Path $abi)){$paths+=@($abi)}
 $paths | Sort-Object | ForEach-Object {"$_=$((Get-FileHash $_ -Algorithm SHA256).Hash)"}
}
if(!$LpCache){$LpCache=if($LpVersion -eq '5.5.15'){'D:\.cache\oblp-editor'}else{'D:\.cache\oblp-latest'}}
$LpCache=(Resolve-Path $LpCache).Path
$boundInputs=Input-Provenance
$profile="lp-$LpVersion"
$target=Join-Path $root "target/$profile"
New-Item -ItemType Directory -Force $target | Out-Null
# Always discard this profile's stale class/library inputs, never touch the other profile.
foreach($dir in @('classes','test-classes','compile-libs')){ $path=Join-Path $target $dir;if(Test-Path $path){Remove-Item -Recurse -Force $path};New-Item -ItemType Directory $path | Out-Null }
$compile=Join-Path $target 'compile-libs'
$standalone=Join-Path $LpCache 'luckperms-standalone.jar'
$internal=Join-Path $LpCache 'luckperms-internal.jar'
# Inspect real official version constants before compiling, not a user-labelled cache directory.
if($LpVersion -eq '5.5.15'){
 $versionText=& javap -classpath $standalone -c me.lucko.luckperms.standalone.app.LuckPermsApplication
}else{
 $versionText=& javap -classpath $internal -constants me.lucko.luckperms.common.util.BuildInfo
}
if($LASTEXITCODE -ne 0 -or !(($versionText -join "`n") -match ('(?:String |VERSION = ")'+[regex]::Escape($LpVersion)+'(?:";|\s|$)'))){throw "Cache version does not match exact $profile"}
# Also verify outer Jar's embedded engine is exactly the supplied internal Jar.
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip=[IO.Compression.ZipFile]::OpenRead($standalone)
try {
 $entry=$zip.GetEntry('luckperms-standalone.jarinjar');if(!$entry){throw 'Official embedded engine missing'}
 $stream=$entry.Open();$sha=[Security.Cryptography.SHA256]::Create()
 try {$embeddedHash=[Convert]::ToHexString($sha.ComputeHash($stream))} finally {$stream.Dispose();$sha.Dispose()}
} finally {$zip.Dispose()}
if($embeddedHash -ne (Get-FileHash $internal -Algorithm SHA256).Hash){throw 'Standalone and internal Jar do not form the same exact official build'}
# Only copy official runtime-remapped libs into this profile's compile-only directory.
if(!$OfficialLibs){$OfficialLibs=Join-Path $LpCache 'libs'}
foreach($name in @('okhttp-3.14.9-remapped.jar','okio-1.17.6-remapped.jar')){
 if($IsolatedContainer){& docker cp "${IsolatedContainer}:/opt/luckperms/data/libs/$name" (Join-Path $compile $name);if($LASTEXITCODE -ne 0){throw "Official $name copy failed"}}
 else {Copy-Item (Join-Path $OfficialLibs $name) (Join-Path $compile $name)}
}
$separator=[IO.Path]::PathSeparator
$cp=@($standalone,$internal,(Join-Path $compile '*')) -join $separator
$classes=Join-Path $target 'classes'
$sources=@((Get-ChildItem (Join-Path $root 'src/main/java') -Recurse -Filter *.java).FullName)+@((Get-ChildItem (Join-Path $root "src/profile/$LpVersion/java") -Recurse -Filter *.java).FullName)
& javac -encoding UTF-8 --release 21 -cp $cp -d $classes $sources
if($LASTEXITCODE -ne 0){throw 'Java compilation failed'}
Copy-Item (Join-Path $root 'src/main/resources/extension.json') $classes
$artifact=Join-Path $target "editor-bridge-1.0.0-$profile.jar"
# Fixed ZIP timestamps make identical official inputs/source produce identical primary artifacts.
& jar --create --date=2020-01-01T00:00:00Z --file $artifact -C $classes .
if($LASTEXITCODE -ne 0){throw 'Jar packaging failed'}
Write-Host 'OBLP_CI_STAGE=ABI'
$tests=Join-Path $target 'test-classes'
& javac -encoding UTF-8 --release 21 -cp (@($classes,$cp) -join $separator) -d $tests (Get-ChildItem (Join-Path $root 'src/test/java') -Recurse -Filter *.java).FullName
if($LASTEXITCODE -ne 0){throw 'Test compilation failed'}
# Inspect every production class's constant pool; test-only reflection resolves exact descriptors.
$names=(Get-ChildItem $classes -Recurse -Filter *.class).FullName | ForEach-Object {($_.Substring($classes.Length+1) -replace '[\\/]','.' -replace '\.class$','')}
$bytecode=& javap -classpath (@($classes,$cp) -join $separator) -p -verbose $names
if($LASTEXITCODE -ne 0){throw 'javap failed'}
$bytecode | Set-Content -Encoding utf8 (Join-Path $target 'production-javap.txt')
$refs=@($bytecode | ForEach-Object {
 if($_ -match '// (Method(?:ref)?|InterfaceMethod(?:ref)?|Field(?:ref)?) ((?:me/lucko/luckperms|net/luckperms)/[^. ]+)\.([^:]+):(.+)$'){
  "$($Matches[1] -replace 'ref$','')|$($Matches[2])|$($Matches[3].Trim('"'))|$($Matches[4])"
 }
} | Sort-Object -Unique)
$abi=Join-Path $target 'official-abi-refs.txt';$refs | Set-Content -Encoding utf8 $abi
$runCp=@($tests,$classes,$cp) -join $separator
$boundOutputs=(Output-Provenance) -join "`n"
$results=Join-Path $target 'test-results.txt'
"profile=$profile cache=$LpCache embeddedSHA256=$embeddedHash" | Set-Content -Encoding utf8 $results
$suiteResults=@()
foreach($test in @('BridgeTests','RealtimeSafetyTests','ProfileTests','AbiLinkageTests','LifecycleTests','StorageOutcomeTests')){
 if((Input-Provenance) -ne $boundInputs -or ((Output-Provenance) -join "`n") -ne $boundOutputs){throw 'Inputs or compiled outputs changed before suite'}
 [string[]]$argsForTest=@()
 if($test -eq 'AbiLinkageTests'){$argsForTest=@($abi)}
 Write-Host "::group::Java $test ($profile)"
 $raw=@(& java -ea -cp $runCp "org.oblp.editorbridge.$test" @argsForTest 2>&1)
 $exit=$LASTEXITCODE
 $raw | Tee-Object -FilePath $results -Append | Write-Host
 Write-Host '::endgroup::'
 $pass=@($raw | ForEach-Object {if("$_" -match '^PASS (\d+)(?: exact official method/constructor refs \+ (\d+) field refs)?(?:\s|$)'){$n=[int]$Matches[1];if($Matches[2]){$n+=[int]$Matches[2]};$n}})
 $ok=$exit -eq 0 -and $pass.Count -eq 1 -and $pass[0] -gt 0
 $suiteResults+=@{suite=$test;checks=if($pass.Count -eq 1){$pass[0]}else{0};exit_code=$exit;result=if($ok){'PASS'}else{'FAIL'};scope='explicit Java main; not public editor E2E';e2e_status='NOT_EXECUTED_PUBLIC_EDITOR';stdout=@($raw | ForEach-Object {"$_"})}
 $suiteResults | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 (Join-Path $target 'java-suites.json')
 if(!$ok){throw "$test failed or lacked positive PASS check count for $profile"}
}
if($Maven){
 & mvn -f (Join-Path $root 'pom.xml') "-Dlp.cache=$LpCache" "-Dlp.version=$LpVersion" "-Dlp.compile=$compile" package
 if($LASTEXITCODE -ne 0){throw 'Maven build failed'}
}
Get-FileHash $artifact -Algorithm SHA256 | Format-List | Out-String | Add-Content $results
Write-Host "Built $artifact; all explicit test mains passed. No deployment or public socket E2E performed."
