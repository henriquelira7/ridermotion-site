"""Gera os dados da ANP usados no app: postos e as fiscalizações de cada um.

Fontes (dados abertos da ANP, atualizados todo mês):
- Cadastro dos revendedores varejistas de combustíveis (CNPJ, razão social, endereço, bandeira).
- Ações de fiscalização do abastecimento, a partir de 2019 (autos de infração, notificações,
  interdições...), a base do painel dinâmico de fiscalização.

O site https://anpcomvcpostos.anp.gov.br/ não tem API pública; estes arquivos são a mesma
informação em formato aberto. Rodar a partir da raiz do projeto (precisa de internet):

    python scripts/build-anp-postos.py
    python scripts/build-anp-postos.py cadastro.csv fisc.xlsx   (arquivos já baixados)

Saída: assets/data/anp/<UF>.anp (JSON em UTF-8; a extensão própria faz o Metro tratar o arquivo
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
from collections import defaultdict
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

# ANP_OUT troca a pasta de saída (o GitHub Actions do site grava em dados/anp)
OUT = Path(os.environ.get('ANP_OUT', 'assets/data/anp'))
# ANP_STAMP=today: a data do arquivo é a do dia em que foi gerado (o cadastro, com a bandeira,
# muda sem que apareça fiscalização nova; assim o app sabe que o arquivo é mais novo)
STAMP_TODAY = os.environ.get('ANP_STAMP') == 'today'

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


def clean(s) -> str:
    s = re.sub(r'\s+', ' ', str(s or '')).strip()
    # algumas linhas do cadastro vêm em UTF-8 lido como latin-1 ("COMÃ\x89RCIO" -> "COMÉRCIO")
    if 'Ã' in s or 'Â' in s:
        try:
            s = s.encode('latin-1').decode('utf-8')
        except UnicodeError:
            pass
    return s


def main():
    if len(sys.argv) == 3:
        cad, fis = Path(sys.argv[1]), Path(sys.argv[2])
    else:
        tmp = Path(tempfile.mkdtemp(prefix='anp-'))
        cad = fetch(CADASTRO, tmp / 'cadastro.csv')
        fis = fetch(FISCALIZACAO, tmp / 'fisc.xlsx')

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
        by_uf[r[col['UF']].strip()][cnpj] = [
            clean(r[col['RAZAOSOCIAL']]),
            clean(r[col['ENDERECO']]),
            clean(r[col['BAIRRO']]),
            r[col['CEP']].strip(),
            clean(r[col['MUNICIPIO']]),
            clean(r[col['BANDEIRA']]),
            events,
        ]

    OUT.mkdir(parents=True, exist_ok=True)
    total = 0
    for uf, postos in sorted(by_uf.items()):
        stamp = max(latest, datetime.date.today()) if STAMP_TODAY else latest
        data = {'updated': stamp.isoformat(), 'postos': postos}
        (OUT / f'{uf}.anp').write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        total += len(postos)
    print(f'ok: {total} postos em {len(by_uf)} estados; fiscalizações até {latest}')
    print('estados:', ' '.join(sorted(by_uf)))


if __name__ == '__main__':
    sys.exit(main())
