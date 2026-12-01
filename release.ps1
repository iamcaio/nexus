# ===========================================================================
#  NEXUS - publicar uma versao, de ponta a ponta
# ===========================================================================
#  Uso:
#     .\release.ps1 -Version X.Y.Z -Notes "- Corrigido X`n- Adicionado Y"
#     .\release.ps1 -Version X.Y.Z -DryRun     (mostra o que faria, sem fazer)
#     .\release.ps1 -Version X.Y.Z -Obrigatoria (o app pede a atualizacao como obrigatoria)
#
#  Faz, nesta ordem, e para em qualquer erro:
#     1. Sincroniza a versao nos tres arquivos e compila (build.ps1)
#     2. Roda verificar.py - aborta se algo falhar
#     3. Commita com mensagem DERIVADA do codigo, nao digitada
#     4. Cria a tag vX.Y.Z
#     5. Faz push do commit e da tag
#     6. Cria o Release no GitHub e sobe o instalador (se o gh existir)
#     7. Confere no GitHub que o Release publicado e o "latest" e que o
#        SHA-256 do instalador la bate com o arquivo local
#
#  O app le as atualizacoes direto do GitHub Releases (desde a 0.1.7).
#  Nao ha mais JSON para colar no Firebase: o /stable fica parado na 6.3.23,
#  a versao ponte para quem ainda usa versoes antigas.
# ===========================================================================
#
#  POR QUE ESTE SCRIPT EXISTE
#
#  Uma versao vive em SEIS lugares: nexus.py, version_info.txt, o .iss, a
#  mensagem do commit, a tag do git e o manifesto do Firebase. Mantendo isso a
#  mao, eles divergem - e divergiram:
#
#     commit "NEXUS 6.1.1"  ->  continha codigo 6.1.0
#     commit "NEXUS 6.0.2"  ->  continha codigo 6.1.0
#
#  Nada disso quebra o app. Quebra a sua capacidade de responder "que codigo
#  esta rodando na maquina do usuario?" - que e a pergunta que importa quando
#  aparece um bug.
#
#  A defesa aqui: a mensagem do commit e a tag sao LIDAS do nexus.py depois do
#  build. Elas nao podem mentir, porque nao sao digitadas.
# ===========================================================================

param(
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$Notes = "",
    [string]$Repo = "iamcaio/nexus",
    [switch]$DryRun,
    [switch]$SkipBuild,
    [switch]$Obrigatoria
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Etapa($n, $txt) { Write-Host "`n[$n/7] $txt" -ForegroundColor Cyan }
function Detalhe($txt)   { Write-Host "      $txt" -ForegroundColor DarkGray }
function Aviso($txt)     { Write-Host "      $txt" -ForegroundColor Yellow }
function Executar($cmd) {
    if ($DryRun) { Write-Host "      [dry-run] $cmd" -ForegroundColor Magenta; return }
    Write-Host "      > $cmd" -ForegroundColor DarkGray
    Invoke-Expression $cmd
    if ($LASTEXITCODE -ne 0) { throw "Falhou: $cmd" }
}

if ($Version -notmatch '^\d+\.\d+\.\d+$') {
    throw "Versao deve ser X.Y.Z. Recebido: '$Version'"
}
if ($DryRun) {
    Write-Host "`n*** MODO DRY-RUN - nada sera alterado ***" -ForegroundColor Magenta
}

# ---------------------------------------------------------------------------
#  0. A versao nao pode ser menor que a ultima publicada
# ---------------------------------------------------------------------------
# A numeracao recomecou em 0.0.1 depois da 6.3.x: 6.x ou maior e a serie
# antiga (0), 0.x-5.x a serie nova (1). Mesma regra do updater (_versao_chave).
function Get-ChaveVersao([string]$v) {
    $x = [version]($v -replace '^v', '')
    $serie = if ($x.Major -ge 6) { 0 } else { 1 }
    return '{0}.{1:D5}.{2:D5}.{3:D5}' -f $serie, $x.Major, $x.Minor, [math]::Max($x.Build, 0)
}
$tags = @(git tag -l "v*" 2>$null)
if ($tags.Count -gt 0) {
    $maior = $tags |
        Sort-Object -Property @{ Expression = { Get-ChaveVersao $_ } } -Descending |
        Select-Object -First 1
    $maior = $maior -replace '^v', ''
    if ((Get-ChaveVersao $Version) -le (Get-ChaveVersao $maior)) {
        Write-Host ""
        Write-Host "  A versao $Version nao e maior que a ultima tag (v$maior)." -ForegroundColor Red
        Write-Host ""
        Write-Host "  O updater compara numericamente: quem tem v$maior instalada" -ForegroundColor Yellow
        Write-Host "  NUNCA receberia a $Version. O app diria 'esta atualizado' -" -ForegroundColor Yellow
        Write-Host "  corretamente - e o seu teste pareceria quebrado." -ForegroundColor Yellow
        Write-Host ""
        throw "Use uma versao maior que $maior."
    }
    Detalhe "ultima tag: v$maior -> publicando $Version"
} else {
    Aviso "nenhuma tag local encontrada. Se voce criou releases pela interface"
    Aviso "do GitHub, rode 'git fetch --tags' antes para esta checagem valer."
}

# ---------------------------------------------------------------------------
#  1. BUILD
# ---------------------------------------------------------------------------
Etapa 1 "Sincronizando versao e compilando"
if ($SkipBuild) {
    Detalhe "-SkipBuild: reaproveitando o build existente"
} else {
    $argsBuild = "-Version $Version -BaseUrl `"https://github.com/$Repo/releases/download`""
    if ($Notes) { $argsBuild += " -Notes `"$Notes`"" }
    Executar ".\build.ps1 $argsBuild"
}

# ---------------------------------------------------------------------------
#  2. VERIFICAR - a versao real vem daqui, nao do parametro
# ---------------------------------------------------------------------------
Etapa 2 "Verificacoes"
if (-not $DryRun) {
    python verificar.py
    if ($LASTEXITCODE -ne 0) {
        throw "verificar.py falhou. Corrija antes de publicar."
    }
}

# Le a versao DO CODIGO. Se divergir do parametro, algo deu errado no build.
$py = Get-Content -Raw -Encoding UTF8 "nexus.py"
if ($py -match 'APP_VERSION = "v([\d.]+)"') {
    $versaoReal = $Matches[1]
} else {
    throw "Nao foi possivel ler APP_VERSION do nexus.py."
}
if ($versaoReal -ne $Version -and -not $DryRun) {
    throw "O codigo diz $versaoReal mas voce pediu $Version. O build nao aplicou a versao."
}
Detalhe "versao confirmada no codigo: $versaoReal"

# ---------------------------------------------------------------------------
#  3. COMMIT - mensagem derivada, nunca digitada
# ---------------------------------------------------------------------------
Etapa 3 "Commit"
$msg = "NEXUS $versaoReal"
if ($Notes) {
    $primeira = ($Notes -split "`n")[0].Trim().TrimStart('-', ' ')
    if ($primeira) { $msg += " - $primeira" }
}
Detalhe "mensagem: $msg"

Executar "git add -A ."
$pendente = git diff --cached --name-only
if (-not $pendente -and -not $DryRun) {
    Aviso "nada para commitar - o codigo ja esta commitado nesta versao"
} else {
    Executar "git commit -m `"$msg`""
}

# ---------------------------------------------------------------------------
#  4. TAG
# ---------------------------------------------------------------------------
Etapa 4 "Tag v$versaoReal"
$existe = git tag -l "v$versaoReal"
if ($existe) {
    throw "A tag v$versaoReal ja existe. Escolha outra versao - reutilizar tag " +
          "faz o Release apontar para codigo diferente do que ele diz conter."
}
Executar "git tag -a v$versaoReal -m `"$msg`""

# ---------------------------------------------------------------------------
#  5. PUSH
# ---------------------------------------------------------------------------
Etapa 5 "Enviando para o GitHub"
Executar "git push origin main"
Executar "git push origin v$versaoReal"

# ---------------------------------------------------------------------------
#  6. RELEASE + UPLOAD DO INSTALADOR
# ---------------------------------------------------------------------------
Etapa 6 "Release no GitHub"
$setup = "dist_installer\NEXUS-Setup-$versaoReal.exe"

if (-not (Test-Path $setup)) {
    Aviso "instalador nao encontrado em $setup"
    Aviso "rode sem -SkipBuild, ou suba o arquivo manualmente."
} else {
    $gh = Get-Command gh -ErrorAction SilentlyContinue
    if ($gh) {
        $notasRelease = if ($Notes) { $Notes } else { "Versao $versaoReal" }
        if ($Obrigatoria) { $notasRelease += " [obrigatoria]" }
        Executar "gh release create v$versaoReal `"$setup`" --title `"NEXUS $versaoReal`" --notes `"$notasRelease`""
        Detalhe "instalador publicado no Releases"
    } else {
        Aviso "GitHub CLI (gh) nao instalado - upload manual necessario:"
        Aviso "  1. https://github.com/$Repo/releases/new?tag=v$versaoReal"
        Aviso "  2. anexe $setup"
        Aviso "  3. Publish release"
        Aviso ""
        Aviso "Para automatizar nas proximas vezes: winget install GitHub.cli"
    }
}

# ---------------------------------------------------------------------------
#  7. CONFERIR O QUE O APP VAI LER
# ---------------------------------------------------------------------------
Etapa 7 "Conferindo o Release no GitHub"
if ($DryRun) {
    Detalhe "[dry-run] conferiria tag e SHA-256 do Release latest"
} elseif (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    Aviso "gh nao instalado: confira manualmente em https://github.com/$Repo/releases/latest"
} else {
    $ok = $false
    for ($i = 0; $i -lt 6 -and -not $ok; $i++) {
        if ($i -gt 0) { Start-Sleep -Seconds 5 }
        $tag = (gh api "repos/$Repo/releases/latest" --jq '.tag_name')
        $dig = ''
        foreach ($linha in @(gh api "repos/$Repo/releases/latest" --jq '.assets[] | [.name, .digest] | @tsv')) {
            $par = $linha -split "`t"
            if ($par[0] -eq "NEXUS-Setup-$versaoReal.exe") { $dig = $par[1] }
        }
        $local = "sha256:" + (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
        $ok = ($tag -eq "v$versaoReal") -and ($dig -eq $local)
    }
    if (-not $ok) {
        Write-Host ""
        Write-Host "  O Release v$versaoReal nao aparece como latest com o SHA-256 certo." -ForegroundColor Red
        Write-Host "  latest: $tag   digest: $dig" -ForegroundColor Red
        Write-Host "  local:  $local" -ForegroundColor Red
        throw "Confira o Release em https://github.com/$Repo/releases antes de avisar os usuarios."
    }
    Detalhe "latest = v$versaoReal, SHA-256 confere com o instalador local"
}

Write-Host ""
Write-Host "Publicado: v$versaoReal. Os apps a partir da 0.1.7 encontram a versao sozinhos no GitHub." -ForegroundColor Green
Write-Host "Nada para colar no Firebase." -ForegroundColor Green
