# Downloads only fixed manifest sources. Uses Windows TLS verification.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
try {
    $uri = [Uri]$env:ZHIMA_DOWNLOAD_URL
    if ($uri.Scheme -ne 'https' -or $uri.Host -notin @('www.python.org', 'files.pythonhosted.org', 'www.gyan.dev')) { throw 'Unsupported source' }
    $request = [Net.HttpWebRequest]::Create($uri)
    $request.Timeout = 30000
    $request.ReadWriteTimeout = 30000
    $request.UserAgent = 'JieziTingke-Component-Manager/1.0'
    $response = $request.GetResponse()
    if ($response.ResponseUri.Scheme -ne 'https') { throw 'HTTPS required' }
    $inputStream = $response.GetResponseStream()
    $output = [IO.File]::Create($env:ZHIMA_DOWNLOAD_TARGET)
    try {
        $buffer = New-Object byte[] 131072
        [long]$count = 0
        $watch = [Diagnostics.Stopwatch]::StartNew()
        while (($n = $inputStream.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $output.Write($buffer, 0, $n)
            $count += $n
            if ($watch.ElapsedMilliseconds -ge 250) {
                Write-Output ('@download ' + (@{bytes=$count;total=$response.ContentLength} | ConvertTo-Json -Compress))
                $watch.Restart()
            }
        }
        Write-Output ('@download ' + (@{bytes=$count;total=$count} | ConvertTo-Json -Compress))
    } finally { $output.Dispose(); $inputStream.Dispose(); $response.Dispose() }
    exit 0
} catch { Write-Output '@error download failed'; exit 1 }
