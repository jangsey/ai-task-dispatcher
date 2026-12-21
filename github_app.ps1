# Authenticated issue I/O. This file contains no credentials.
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Verify','Comments','PostComment','GitProbe')]
    [string]$Operation,
    [Parameter(Mandatory)][string]$CredentialDir,
    [string]$Repository,
    [int]$Issue
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

function Fail([string]$Code) { throw [InvalidOperationException]::new($Code) }

function ConvertTo-Base64Url([byte[]]$Bytes) {
    [Convert]::ToBase64String($Bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
}

function New-AppJwt([string]$KeyPath, [string]$Issuer) {
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $header = ConvertTo-Base64Url ([Text.Encoding]::UTF8.GetBytes('{"alg":"RS256","typ":"JWT"}'))
    $claims = @{iat=$now-60; exp=$now+480; iss=$Issuer} | ConvertTo-Json -Compress
    $payload = ConvertTo-Base64Url ([Text.Encoding]::UTF8.GetBytes($claims))
    $inputText = "$header.$payload"
    $rsa = [Security.Cryptography.RSA]::Create()
    $chars = [IO.File]::ReadAllText($KeyPath).ToCharArray()
    try {
        $rsa.ImportFromPem($chars)
        $signature = $rsa.SignData(
            [Text.Encoding]::ASCII.GetBytes($inputText),
            [Security.Cryptography.HashAlgorithmName]::SHA256,
            [Security.Cryptography.RSASignaturePadding]::Pkcs1
        )
        "$inputText.$(ConvertTo-Base64Url $signature)"
    } finally {
        [Array]::Clear($chars)
        $rsa.Dispose()
    }
}

function Invoke-AppApi {
    param([string]$Path,[string]$Bearer,[string]$Method='GET',[hashtable]$Body)
    $args = @{
        Uri = 'https://api.github.com' + $Path
        Method = $Method
        Headers = @{
            Authorization = 'Bearer ' + $Bearer
            Accept = 'application/vnd.github+json'
            'X-GitHub-Api-Version' = '2022-11-28'
        }
        MaximumRedirection = 0
        TimeoutSec = 25
        ErrorAction = 'Stop'
    }
    if ($Body) {
        $args.Body = $Body | ConvertTo-Json -Compress -Depth 5
        $args.ContentType = 'application/json; charset=utf-8'
    }
    try {
        Invoke-RestMethod @args
    } catch {
        $response = $_.Exception.Response
        $status = if ($response) { [int]$response.StatusCode } else { 0 }
        if ($status -eq 429 -or ($status -eq 403 -and $response.Headers.Contains('Retry-After'))) { Fail 'github_rate_limit' }
        if ($status -in 401,403,404) { Fail 'github_access' }
        Fail 'github_unavailable'
    }
}

function Assert-ProtectedPath([string]$Path,[bool]$IsDirectory) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -ne $IsDirectory -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Fail 'invalid_configuration'
    }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $acl = Get-Acl -LiteralPath $item.FullName
    if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $identity) { Fail 'invalid_configuration' }
    if ($IsDirectory -and -not $acl.AreAccessRulesProtected) { Fail 'invalid_configuration' }
    $rules = $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])
    $allows = @($rules | Where-Object AccessControlType -eq Allow)
    if (-not ($allows | Where-Object {$_.IdentityReference.Value -eq $identity})) { Fail 'invalid_configuration' }
    if ($allows | Where-Object {$_.IdentityReference.Value -notin @($identity,'S-1-5-18')}) { Fail 'invalid_configuration' }
}

function New-ScopedToken([string]$Jwt,[long]$InstallationId,[string[]]$Names,[hashtable]$Permissions) {
    $response = Invoke-AppApi -Path "/app/installations/$InstallationId/access_tokens" -Bearer $Jwt -Method POST -Body @{
        repositories = $Names
        permissions = $Permissions
    }
    if (-not $response.token -or [DateTimeOffset]$response.expires_at -le [DateTimeOffset]::UtcNow.AddMinutes(2)) {
        Fail 'github_invalid_response'
    }
    $response
}

function Invoke-ReadOnlyGit([string]$Repo,[string]$Bearer) {
    $git = Get-Command git.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1
    $info = [Diagnostics.ProcessStartInfo]::new($git.Source)
    $info.WorkingDirectory = $CredentialDir
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($arg in @('ls-remote',"https://github.com/$Repo.git",'HEAD')) { $info.ArgumentList.Add($arg) }
    foreach ($key in @($info.Environment.Keys)) {
        if ($key -match '^(GIT_TRACE|GIT_CURL_VERBOSE|GIT_CONFIG|GIT_DIR$|GIT_WORK_TREE$|GIT_ASKPASS$|SSH_ASKPASS$)') {
            [void]$info.Environment.Remove($key)
        }
    }
    $info.Environment['GIT_CONFIG_NOSYSTEM'] = '1'
    $info.Environment['GIT_CONFIG_GLOBAL'] = 'NUL'
    $info.Environment['GIT_TERMINAL_PROMPT'] = '0'
    $info.Environment['GCM_INTERACTIVE'] = 'Never'
    $info.Environment['GIT_CONFIG_COUNT'] = '3'
    $info.Environment['GIT_CONFIG_KEY_0'] = "http.https://github.com/$Repo.git.extraheader"
    $info.Environment['GIT_CONFIG_VALUE_0'] = 'Authorization: Basic ' + [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes("x-access-token:$Bearer"))
    $info.Environment['GIT_CONFIG_KEY_1'] = 'credential.helper'
    $info.Environment['GIT_CONFIG_VALUE_1'] = ''
    $info.Environment['GIT_CONFIG_KEY_2'] = 'http.followRedirects'
    $info.Environment['GIT_CONFIG_VALUE_2'] = 'false'
    $proc = [Diagnostics.Process]::Start($info)
    try {
        $out = $proc.StandardOutput.ReadToEndAsync()
        $ignored = $proc.StandardError.ReadToEndAsync()
        if (-not $proc.WaitForExit(25000)) {
            $proc.Kill($true)
            Fail 'github_unavailable'
        }
        $match = [regex]::Match($out.GetAwaiter().GetResult(), '(?m)^([a-f0-9]{40})\s+HEAD\s*$')
        if ($proc.ExitCode -ne 0 -or -not $match.Success) { Fail 'github_access' }
        [pscustomobject]@{repository=$Repo;head=$match.Groups[1].Value}
    } finally {
        $info.Environment.Remove('GIT_CONFIG_VALUE_0') | Out-Null
        $proc.Dispose()
    }
}

try {
    Assert-ProtectedPath $CredentialDir $true
    $settingsPath = Join-Path $CredentialDir 'app.json'
    $keyPath = Join-Path $CredentialDir 'private-key.pem'
    Assert-ProtectedPath $settingsPath $false
    Assert-ProtectedPath $keyPath $false
    $cfg = Get-Content -LiteralPath $settingsPath -Raw | ConvertFrom-Json
    $repos = @($cfg.repositories)
    if ($cfg.repositories -isnot [array] -or $repos.Count -eq 0 -or
        @($repos | ForEach-Object {([string]$_).ToLowerInvariant()} | Select-Object -Unique).Count -ne $repos.Count -or
        $cfg.slug -notmatch '^[a-z0-9-]+$' -or $cfg.owner -notmatch '^[a-z0-9-]+$' -or
        $cfg.client_id -notmatch '^[A-Za-z0-9]+$' -or [long]$cfg.app_id -le 0 -or [long]$cfg.installation_id -le 0 -or
        @($repos | Where-Object {$_ -isnot [string] -or $_ -notmatch ('^'+[regex]::Escape($cfg.owner)+'/(?!\.{1,2}$)[a-z0-9_.-]+$')}).Count) {
        Fail 'invalid_configuration'
    }

    if ($Operation -ne 'Verify' -and ($Repository -notin $repos -or ($Operation -ne 'GitProbe' -and $Issue -le 0))) {
        Fail 'invalid_configuration'
    }
    $jwt = New-AppJwt $keyPath $cfg.client_id
    if ($Operation -eq 'Verify') {
        $app = Invoke-AppApi -Path '/app' -Bearer $jwt
        if ($app.id -ne $cfg.app_id -or $app.slug -cne $cfg.slug -or $app.owner.login -cne $cfg.owner) {
            Fail 'invalid_configuration'
        }
        $installation = Invoke-AppApi -Path "/app/installations/$($cfg.installation_id)" -Bearer $jwt
        if ($installation.app_id -ne $cfg.app_id -or $installation.repository_selection -ne 'selected' -or
            $installation.account.login -cne $cfg.owner -or $installation.suspended_at) {
            Fail 'invalid_configuration'
        }
        # Use an un-narrowed, read-only grant here to verify the actual installation scope.
        $grant = Invoke-AppApi -Path "/app/installations/$($cfg.installation_id)/access_tokens" -Bearer $jwt -Method POST -Body @{permissions=@{metadata='read'}}
        $actual = @(
            for ($page = 1; $page -le [Math]::Ceiling($repos.Count / 100.0); $page++) {
                $scope = Invoke-AppApi -Path "/installation/repositories?per_page=100&page=$page" -Bearer $grant.token
                if ($scope.total_count -ne $repos.Count) { Fail 'invalid_configuration' }
                $scope.repositories.full_name
            }
        )
        if ($actual.Count -ne $repos.Count -or (($actual | Sort-Object) -join ',') -ine (($repos | Sort-Object) -join ',')) {
            Fail 'invalid_configuration'
        }
        [pscustomobject]@{app_id=$cfg.app_id;installation_id=$cfg.installation_id;bot=($cfg.slug+'[bot]');repositories=$repos;installation_permissions=$installation.permissions;verified_expires_at=$grant.expires_at} | ConvertTo-Json -Compress -Depth 5
    } elseif ($Operation -eq 'GitProbe') {
        $grant = New-ScopedToken $jwt $cfg.installation_id @($Repository.Split('/')[1]) @{contents='read'}
        Invoke-ReadOnlyGit $Repository $grant.token | ConvertTo-Json -Compress
    } elseif ($Operation -eq 'Comments') {
        $grant = New-ScopedToken $jwt $cfg.installation_id @($Repository.Split('/')[1]) @{issues='read'}
        $rows = [Collections.Generic.List[object]]::new()
        for ($page = 1; $page -le 100; $page++) {
            $pageResult = Invoke-AppApi -Path "/repos/$Repository/issues/$Issue/comments?per_page=100&page=$page" -Bearer $grant.token
            $chunk = @($pageResult)
            foreach ($row in $chunk) {
                if ($null -eq $row) { continue }
                $user = if ($row.user) { @{id=$row.user.id; type=$row.user.type} } else { $null }
                $viaApp = if ($row.performed_via_github_app) {
                    @{id=$row.performed_via_github_app.id; slug=$row.performed_via_github_app.slug}
                } else { $null }
                if ($null -eq $row.PSObject.Properties['performed_via_github_app']) { $viaApp = $true }
                $rows.Add(@{id=$row.id;body=$row.body;user=$user;created_at=$row.created_at;updated_at=$row.updated_at;performed_via_github_app=$viaApp})
            }
            if ($chunk.Count -lt 100) { break }
            if ($page -eq 100) { Fail 'github_invalid_response' }
        }
        ConvertTo-Json -InputObject ($rows.ToArray()) -Depth 5 -Compress
    } else {
        $body = [Console]::In.ReadToEnd()
        if ([string]::IsNullOrWhiteSpace($body) -or $body.Length -gt 4000) { Fail 'invalid_configuration' }
        $grant = New-ScopedToken $jwt $cfg.installation_id @($Repository.Split('/')[1]) @{issues='write'}
        $posted = Invoke-AppApi -Path "/repos/$Repository/issues/$Issue/comments" -Bearer $grant.token -Method POST -Body @{body=$body}
        $expectedUrl = "https://github.com/$Repository/issues/$Issue#issuecomment-$($posted.id)"
        if ($posted.user.login -cne ($cfg.slug+'[bot]') -or [long]$posted.id -le 0 -or $posted.html_url -ine $expectedUrl) {
            Fail 'github_receipt_unverified'
        }
        [pscustomobject]@{id=$posted.id;author=$posted.user.login;html_url=$posted.html_url} | ConvertTo-Json -Compress
    }
} catch {
    $code = $_.Exception.Message
    if ($code -notin @('github_access','github_rate_limit','github_unavailable','github_invalid_response','github_receipt_unverified','invalid_configuration')) {
        $code = 'invalid_configuration'
    }
    [Console]::Error.WriteLine("AUTH_ERROR $code")
    exit 1
} finally {
    $jwt = $null
    $grant = $null
}
