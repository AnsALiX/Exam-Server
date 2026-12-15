# Builds the Linux image and runs pytest in it. Extra arguments go to pytest.
$repo = Split-Path -Parent $PSScriptRoot

docker build -t exam-server $repo
# PowerShell does not stop when a native command fails, so check explicitly.
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# No network: tests need only loopback, and the image contains hping3.
docker run --rm --network none -v "${repo}:/app" exam-server python -m pytest @args
exit $LASTEXITCODE
