param(
 [string]$LpCache = 'D:\.cache\oblp-editor',
 [string]$OfficialLibs = '',
 [string]$IsolatedContainer = '',
 [switch]$Maven
)
$ErrorActionPreference='Stop'
$root=$PSScriptRoot
$target=Join-Path $root 'target'
$compile=Join-Path $target 'compile-libs'
New-Item -ItemType Directory -Force $compile | Out-Null
# Only use official LuckPerms runtime-remapped compile libraries. Never package them in the extension.
if ($OfficialLibs) {
 Copy-Item (Join-Path $OfficialLibs 'okhttp-3.14.9-remapped.jar') (Join-Path $compile 'okhttp-relocated.jar')
 Copy-Item (Join-Path $OfficialLibs 'okio-1.17.6-remapped.jar') (Join-Path $compile 'okio-relocated.jar')
} elseif ($IsolatedContainer) {
 & docker cp "${IsolatedContainer}:/opt/luckperms/data/libs/okhttp-3.14.9-remapped.jar" (Join-Path $compile 'okhttp-relocated.jar'); if($LASTEXITCODE -ne 0){throw 'Official okhttp copy failed'}
 & docker cp "${IsolatedContainer}:/opt/luckperms/data/libs/okio-1.17.6-remapped.jar" (Join-Path $compile 'okio-relocated.jar'); if($LASTEXITCODE -ne 0){throw 'Official okio copy failed'}
}
if(!(Test-Path (Join-Path $compile 'okhttp-relocated.jar'))){throw 'Provide -OfficialLibs (official data/libs) or -IsolatedContainer; no synthetic type stubs permitted'}
$cp="$(Join-Path $LpCache 'luckperms-standalone.jar');$(Join-Path $LpCache 'luckperms-internal.jar');$compile\*"
$classes=Join-Path $target 'classes';New-Item -ItemType Directory -Force $classes | Out-Null
& javac -encoding UTF-8 --release 21 -cp $cp -d $classes (Get-ChildItem (Join-Path $root 'src/main/java') -Recurse -Filter *.java).FullName
if($LASTEXITCODE -ne 0){throw 'Java compilation failed'}
Copy-Item (Join-Path $root 'src/main/resources/extension.json') $classes
& jar --create --file (Join-Path $target 'editor-bridge-1.0.0.jar') -C $classes .
if($LASTEXITCODE -ne 0){throw 'Jar packaging failed'}
$tests=Join-Path $target 'test-classes';New-Item -ItemType Directory -Force $tests | Out-Null
& javac -encoding UTF-8 --release 21 -cp "$classes;$cp" -d $tests (Get-ChildItem (Join-Path $root 'src/test/java') -Recurse -Filter *.java).FullName
if($LASTEXITCODE -ne 0){throw 'Test compilation failed'}
& java -ea -cp "$tests;$classes;$cp" org.oblp.editorbridge.BridgeTests
if($LASTEXITCODE -ne 0){throw 'Bridge tests failed'}
if($Maven){ & mvn -f (Join-Path $root 'pom.xml') "-Dlp.cache=$LpCache" package; if($LASTEXITCODE -ne 0){throw 'Maven build failed'} }
Write-Host 'Compiled official-only extension and passed isolated contract tests. No deployment performed.'
