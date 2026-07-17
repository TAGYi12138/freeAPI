param(
    [string]$EnvironmentName = "freeapi",
    [string]$Adapter = "all",
    [switch]$VisibleBrowser,
    [int]$Port = 8765
)

$ErrorActionPreference = "Stop"
$arguments = @("run", "-n", $EnvironmentName, "freeapi", "serve", "--adapter", $Adapter, "--port", "$Port")
if ($VisibleBrowser) {
    $arguments += "--no-headless"
}
conda @arguments
