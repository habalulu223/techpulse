param(
    [string]$ConfigPath = (Join-Path $PSScriptRoot 'lan_agent_config.json')
)
$ErrorActionPreference = 'Stop'
$config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
$hostName = ([uri]$config.server_url).Host
$ip = [System.Net.IPAddress]::Parse($hostName)
$tlsDir = Join-Path $PSScriptRoot 'tls'
New-Item -ItemType Directory -Force -Path $tlsDir | Out-Null
$certPath = Join-Path $PSScriptRoot $config.tls_cert
$keyPath = Join-Path $PSScriptRoot $config.tls_key

# Keep the certificate trusted by the agent PCs. Never replace either half of
# an existing certificate pair automatically.
if ((Test-Path -LiteralPath $certPath) -or (Test-Path -LiteralPath $keyPath)) {
    throw "TLS certificate or key already exists. Preserving existing files; remove or move them manually only when intentionally rotating the LAN certificate."
}
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $certPath) | Out-Null
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $keyPath) | Out-Null

if (-not ('TechPulsePem' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Security.Cryptography;
public static class TechPulsePem {
    private static byte[] Length(int n) {
        if (n < 128) return new byte[] { (byte)n };
        var bytes = new List<byte>();
        while (n > 0) { bytes.Insert(0, (byte)(n & 255)); n >>= 8; }
        bytes.Insert(0, (byte)(128 | bytes.Count));
        return bytes.ToArray();
    }
    private static byte[] Tagged(byte tag, byte[] data) {
        var result = new List<byte> { tag };
        result.AddRange(Length(data.Length)); result.AddRange(data);
        return result.ToArray();
    }
    private static byte[] Integer(byte[] value) {
        int first = 0;
        while (first < value.Length - 1 && value[first] == 0) first++;
        var data = new List<byte>();
        if ((value[first] & 128) != 0) data.Add(0);
        for (int i = first; i < value.Length; i++) data.Add(value[i]);
        return Tagged(2, data.ToArray());
    }
    public static byte[] EncodeRsaPrivateKey(RSAParameters p) {
        var body = new List<byte>();
        body.AddRange(Integer(new byte[] { 0 })); body.AddRange(Integer(p.Modulus));
        body.AddRange(Integer(p.Exponent)); body.AddRange(Integer(p.D));
        body.AddRange(Integer(p.P)); body.AddRange(Integer(p.Q));
        body.AddRange(Integer(p.DP)); body.AddRange(Integer(p.DQ));
        body.AddRange(Integer(p.InverseQ));
        return Tagged(48, body.ToArray());
    }
}
'@
}

# Use Windows' certificate provider so this also works in Windows PowerShell 5.1
# on .NET Framework, which lacks CertificateRequest and PKCS#8 export APIs.
$certificate = New-SelfSignedCertificate -Type SSLServerAuthentication `
    -Subject "CN=$hostName" -TextExtension @("2.5.29.17={text}IPAddress=$hostName") `
    -CertStoreLocation 'Cert:\CurrentUser\My' -KeyAlgorithm RSA -KeyLength 2048 `
    -Provider 'Microsoft Enhanced RSA and AES Cryptographic Provider' -KeySpec KeyExchange `
    -KeyExportPolicy Exportable -KeyUsage DigitalSignature,KeyEncipherment `
    -HashAlgorithm SHA256 -NotBefore (Get-Date).AddMinutes(-5) -NotAfter (Get-Date).AddYears(2)
try {
    $certBytes = $certificate.Export([System.Security.Cryptography.X509Certificates.X509ContentType]::Cert)
    $rsa = $certificate.PrivateKey
    $keyBytes = [TechPulsePem]::EncodeRsaPrivateKey($rsa.ExportParameters($true))
    $certPem = "-----BEGIN CERTIFICATE-----`r`n$([Convert]::ToBase64String($certBytes, 'InsertLineBreaks'))`r`n-----END CERTIFICATE-----`r`n"
    $keyPem = "-----BEGIN RSA PRIVATE KEY-----`r`n$([Convert]::ToBase64String($keyBytes, 'InsertLineBreaks'))`r`n-----END RSA PRIVATE KEY-----`r`n"
    [System.IO.File]::WriteAllText($certPath, $certPem, [System.Text.Encoding]::ASCII)
    [System.IO.File]::WriteAllText($keyPath, $keyPem, [System.Text.Encoding]::ASCII)
} finally {
    Remove-Item -LiteralPath "Cert:\CurrentUser\My\$($certificate.Thumbprint)" -Force -ErrorAction SilentlyContinue
}

$ruleName = 'TechPulse LAN HTTPS'
Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow -Protocol TCP `
    -LocalAddress $config.server_bind_ip -LocalPort ([int]$config.server_port) `
    -RemoteAddress $config.allowed_subnet -Profile Domain,Private,Public | Out-Null
Write-Host "HTTPS certificate created for $hostName. Firewall access is limited to $($config.allowed_subnet)."
Write-Host "Keep $keyPath private. Copy only $certPath to authorized agent PCs as their trusted CA certificate."
