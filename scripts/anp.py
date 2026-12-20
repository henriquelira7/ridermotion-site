"""Gera os dados da ANP usados no app: postos e as fiscalizações de cada um.

Fontes (dados abertos da ANP, atualizados todo mês):
- Cadastro dos revendedores varejistas de combustíveis (CNPJ, razão social, endereço, bandeira).
- Ações de fiscalização do abastecimento, a partir de 2019 (autos de infração, notificações,
  interdições...), a base do painel dinâmico de fiscalização.
- Camada "Postos de Combustível" do GeoANP (https://geomaps.anp.gov.br/geoanp/), com a posição
  de cada posto (atualizada a cada ~15 dias), lida pelo WFS público do GeoServer da ANP.

O site https://anpcomvcpostos.anp.gov.br/ não tem API pública; estes arquivos são a mesma
informação em formato aberto. Rodar a partir da raiz do projeto (precisa de internet):

    python scripts/build-anp-postos.py
    python scripts/build-anp-postos.py cadastro.csv fisc.xlsx   (arquivos já baixados)

Saída: assets/data/anp/<UF>.anp e assets/data/anp/index.anp (área de cada estado) (JSON em UTF-8; a extensão própria faz o Metro tratar o arquivo
como asset, em vez de pôr 14 MB dentro do código do app). Rodar de novo para atualizar.
"""

import csv
import datetime
import io
import json
import os
import re
import sys
import subprocess
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

import openpyxl

CADASTRO = (
    'https://www.gov.br/anp/pt-br/centrais-de-conteudo/dados-abertos/arquivos/'
    'arquivos-dados-cadastrais-dos-revendedores-varejistas-de-combustiveis-automotivos/'
    'dados-cadastrais-revendedores-varejistas-combustiveis-automoveis.csv'
)
FISCALIZACAO = (
    'https://www.gov.br/anp/pt-br/centrais-de-conteudo/paineis-dinamicos-da-anp/'
    'arquivos-dados-brutos-do-painel-dinamico-da-fiscalizacao-do-abastecimento-da-sfi/'
    'dados-fisc-a-partir-2019.xlsx'
)
GEOANP = 'https://geomaps.anp.gov.br/geoserver/geoanp/ows'
GEO_FIELDS = 'CNPJ_CPF,NOME,NOME_REDUZIDO,RAZAO_SOCIAL,ENDERECO,NUMERO,BAIRRO,MUNICIPIO,UF,CEP,PRC_TIPO,PRC_DISTRIBUIDORA,TELEFONE,DATA_DE_EXTRACAO,geom'
UFS = 'AC AL AM AP BA CE DF ES GO MA MG MS MT PA PB PE PI PR RJ RN RO RR RS SC SE SP TO'.split()

# ANP_OUT troca a pasta de saída (o GitHub Actions do site grava em dados/anp)
OUT = Path(os.environ.get('ANP_OUT', 'assets/data/anp'))
# A data do arquivo é sempre a do dia em que foi gerado (o cadastro e as posições mudam sem que
# apareça fiscalização nova; assim o app sabe que o arquivo é mais novo). ANP_STAMP não é mais usado.

# Procedimento de fiscalização -> código curto (o app traduz de volta, ver src/features/fuel/anp.ts)
PROC = {
    'Auto de Infração': 'AI',
    'Notificação': 'N',
    'Auto de Interdição': 'INT',
    'Auto de Apreensão': 'APR',
    'Medida Reparadora de Conduta': 'MRC',
    'Termo Final de Medida Cautelar': 'MC',
    'Boletim de Fiscalização': 'B',
    'Termo de Coleta de Amostra': 'TCA',
}
# Só entram documentos que dizem algo ao motorista; boletins/coletas "sem ocorrência" ficam de fora.
QUIET = {'B', 'TCA'}


def fetch(url: str, dest: Path) -> Path:
    """Baixa com o curl (o servidor do gov.br derruba a conexão do urllib do Python)."""
    print('baixando', url.rsplit('/', 1)[-1], '...', flush=True)
    subprocess.run(['curl', '-sSLf', '--retry', '3', '-o', str(dest), url], check=True)
    return dest


def fetch_geo(uf: str, dest: Path) -> list:
    """Postos de um estado com a posição (GeoServer WFS do GeoANP)."""
    print('baixando GeoANP', uf, '...', flush=True)
    subprocess.run([
        'curl', '-sSLf', '--retry', '3', '-G', GEOANP, '-o', str(dest),
        '--data-urlencode', 'service=WFS', '--data-urlencode', 'version=1.0.0',
        '--data-urlencode', 'request=GetFeature',
        '--data-urlencode', 'typeName=geoanp:postos_de_combustivel',
        '--data-urlencode', 'outputFormat=application/json',
        '--data-urlencode', f'propertyName={GEO_FIELDS}',
        '--data-urlencode', f"CQL_FILTER=UF='{uf}'",
    ], check=True)
    return json.loads(dest.read_text(encoding='utf-8'))['features']


def clean(s) -> str:
    s = re.sub(r'\s+', ' ', str(s or '')).strip()
    # algumas linhas do cadastro vêm em UTF-8 lido como latin-1 ("COMÃ\x89RCIO" -> "COMÉRCIO")
    if 'Ã' in s or 'Â' in s:
        try:
            s = s.encode('latin-1').decode('utf-8')
        except UnicodeError:
            pass
    return s


def geo_extra(pr: dict | None, razao: str) -> list:
    """[lat, lon, nome fantasia, telefone] do GeoANP (vazio se o posto não está lá)."""
    if not pr:
        return []
    nome = clean(pr.get('NOME') or pr.get('NOME_REDUZIDO'))
    if nome.upper() == razao.upper():
        nome = ''
    return [round(pr['_lat'], 5), round(pr['_lon'], 5), nome, clean(pr.get('TELEFONE'))]


def drop_outliers(by_uf: dict) -> int:
    """Tira a posição de postos muito fora do conjunto do próprio estado (erro no GeoANP)."""
    dropped = 0
    # posição "padrão" repetida em vários postos (o GeoANP põe vários na mesma coordenada
    # quando não sabe onde ficam): ninguém tem a posição
    same = Counter((p[7], p[8]) for postos in by_uf.values() for p in postos.values() if len(p) > 8)
    for postos in by_uf.values():
        for cnpj, p in postos.items():
            if len(p) > 8 and same[(p[7], p[8])] >= 4:
                postos[cnpj] = p[:7]
                dropped += 1
    for postos in by_uf.values():
        pts = sorted((p[8], p[7]) for p in postos.values() if len(p) > 8)
        if len(pts) < 20:
            continue
        xs = sorted(x for x, _ in pts)
        ys = sorted(y for _, y in pts)
        k = max(1, len(pts) // 200)  # corta 0,5% de cada ponta
        west, east = xs[k] - 0.5, xs[-1 - k] + 0.5
        south, north = ys[k] - 0.5, ys[-1 - k] + 0.5
        for cnpj, p in postos.items():
            if len(p) > 8 and not (west <= p[8] <= east and south <= p[7] <= north):
                postos[cnpj] = p[:7]
                dropped += 1
    return dropped


def main():
    tmp = Path(tempfile.mkdtemp(prefix='anp-'))
    if len(sys.argv) == 3:
        cad, fis = Path(sys.argv[1]), Path(sys.argv[2])
    else:
        cad = fetch(CADASTRO, tmp / 'cadastro.csv')
        fis = fetch(FISCALIZACAO, tmp / 'fisc.xlsx')

    # posição e nome fantasia por CNPJ (só postos revendedores; os de aviação ficam fora)
    geo: dict[str, dict] = {}
    for uf in UFS:
        for f in fetch_geo(uf, tmp / f'geo-{uf}.json'):
            pr = f['properties']
            g = f.get('geometry')
            if not g or 'AVIA' in (pr.get('PRC_TIPO') or '').upper():
                continue
            cnpj = (pr.get('CNPJ_CPF') or '').strip()
            if cnpj:
                pr['_lon'], pr['_lat'] = g['coordinates'][:2]
                geo[cnpj] = pr
    geo_date = max((p.get('DATA_DE_EXTRACAO') or '')[:10] for p in geo.values()) if geo else ''

    # documentos por CNPJ: número do documento -> [data, código, [resultados]]
    docs: dict[str, dict] = defaultdict(dict)
    latest = datetime.date(2000, 1, 1)
    wb = openpyxl.load_workbook(fis, read_only=True)
    ws = wb.worksheets[0]
    header = None
    for row in ws.iter_rows(values_only=True):
        if header is None:
            header = row
            continue
        uf, mun, bairro, end, cnpj, nome, seg, data, num, proc, res = row[:11]
        if not seg or 'Revenda de Combust' not in seg or not cnpj:
            continue
        p = clean(proc)
        code = PROC.get(p) or (
            'SUS' if p.startswith('Ato de Início de Suspens')
            else 'FSUS' if p.startswith('Ato de Término de Suspens')
            else p[:40]
        )
        d = data.date() if isinstance(data, datetime.datetime) else None
        if d and d > latest:
            latest = d
        entry = docs[str(cnpj)].setdefault(str(num), [d.isoformat() if d else '', code, []])
        r = clean(res)
        if r and r not in entry[2]:
            entry[2].append(r)

    by_uf: dict[str, dict] = defaultdict(dict)
    text = cad.read_bytes().decode('latin-1')
    rows = csv.reader(io.StringIO(text), delimiter=';')
    head = next(rows)
    col = {name: i for i, name in enumerate(head)}
    for r in rows:
        if len(r) < len(head):
            continue
        cnpj = r[col['CNPJ']].strip()
        events = []
        for d, code, results in docs.get(cnpj, {}).values():
            if code in QUIET and all('Sem Registro' in x for x in results):
                continue
            events.append([d, code, results])
        events.sort(key=lambda e: e[0], reverse=True)
        razao = clean(r[col['RAZAOSOCIAL']])
        by_uf[r[col['UF']].strip()][cnpj] = [
            razao,
            clean(r[col['ENDERECO']]),
            clean(r[col['BAIRRO']]),
            r[col['CEP']].strip(),
            clean(r[col['MUNICIPIO']]),
            clean(r[col['BANDEIRA']]),
            events,
            *geo_extra(geo.pop(cnpj, None), razao),
        ]
    in_cadastro = sum(len(v) for v in by_uf.values())
    # postos que só estão no GeoANP (cadastro ainda sem eles): entram com a distribuidora
    for cnpj, pr in geo.items():
        events = [[d, code, res] for d, code, res in docs.get(cnpj, {}).values()
                  if not (code in QUIET and all('Sem Registro' in x for x in res))]
        events.sort(key=lambda e: e[0], reverse=True)
        razao = clean(pr.get('RAZAO_SOCIAL'))
        num = clean(pr.get('NUMERO'))
        by_uf[clean(pr.get('UF'))][cnpj] = [
            razao,
            clean(pr.get('ENDERECO')) + (f', {num}' if num else ''),
            clean(pr.get('BAIRRO')),
            clean(pr.get('CEP')),
            clean(pr.get('MUNICIPIO')),
            clean(pr.get('PRC_DISTRIBUIDORA')),
            events,
            *geo_extra(pr, razao),
        ]

    OUT.mkdir(parents=True, exist_ok=True)
    total = 0
    located = 0
    # data do arquivo = dia em que foi gerado (o app usa o mais novo entre o embutido e o baixado)
    stamp = max(latest, datetime.date.today())
    dropped = drop_outliers(by_uf)
    index = {}
    for uf, postos in sorted(by_uf.items()):
        if not uf:
            continue
        data = {'updated': stamp.isoformat(), 'geo': geo_date, 'postos': postos}
        (OUT / f'{uf}.anp').write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        total += len(postos)
        pts = [(p[8], p[7]) for p in postos.values() if len(p) > 8]
        located += len(pts)
        if pts:
            index[uf] = [round(min(x for x, _ in pts), 3), round(min(y for _, y in pts), 3),
                         round(max(x for x, _ in pts), 3), round(max(y for _, y in pts), 3)]
    (OUT / 'index.anp').write_text(json.dumps({'updated': stamp.isoformat(), 'ufs': index},
                                              separators=(',', ':')), encoding='utf-8')
    print(f'ok: {total} postos em {len(by_uf)} estados; fiscalizações até {latest}')
    print(f'posições descartadas (fora do estado): {dropped}')
    print(f'com posição: {located} ({in_cadastro} do cadastro, {total - in_cadastro} só no GeoANP); GeoANP de {geo_date}')
    print('estados:', ' '.join(sorted(by_uf)))


if __name__ == '__main__':
    sys.exit(main())
