"""Leitura - app pessoal de leitura na bandeja do Windows.

- Estante, registro de leitura (cronometro opcional), insights e revisao espacada.
- Tudo local: banco SQLite em dados/leitura.db, sem conta, sem nuvem, sem custo.
- Icone na bandeja; clique abre a janela (Edge em modo app). Atalho global Ctrl+Alt+L.

Uso:  pythonw leitura.py              (normal, com bandeja)
      python leitura.py --sem-bandeja (so o servidor, para testes)
"""
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DADOS = Path(os.environ.get("LEITURA_DADOS") or (APP_DIR / "dados"))
DB_PATH = DADOS / "leitura.db"
BACKUPS = DADOS / "backups"
PERFIL_EDGE = DADOS / "perfil_janela"
PORTA = int(os.environ.get("LEITURA_PORTA", "47616"))
TITULO = "Leitura"
MAX_CORPO = 2 * 1024 * 1024
BACKUPS_GUARDAR = 8
TIPOS = {
    ".css": "text/css; charset=utf-8", ".png": "image/png", ".ico": "image/x-icon",
    ".svg": "image/svg+xml", ".woff": "font/woff", ".woff2": "font/woff2",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}
IS_WIN = sys.platform == "win32"
STATUS = ("lendo", "quero_ler", "lido", "abandonado")
INTERVALOS = (1, 3, 7, 14, 30, 60)  # dias entre revisoes (caixas de Leitner)
RE_ID = re.compile(r"^/api/(livros|insights)/(\d+)$")
RE_REV = re.compile(r"^/api/revisao/(\d+)$")

_lock = threading.RLock()
_abrir_janela = lambda: None  # trocado em main()
_conn = None


# ---------------------------------------------------------------- banco
def conectar():
    global _conn
    with _lock:
        if _conn is None:
            DADOS.mkdir(parents=True, exist_ok=True)
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA foreign_keys = ON")
            _conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS livros (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    titulo TEXT NOT NULL, autor TEXT NOT NULL DEFAULT '',
                    paginas INTEGER, capa_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'quero_ler',
                    pagina_atual INTEGER NOT NULL DEFAULT 0,
                    nota INTEGER, criado_em TEXT NOT NULL,
                    iniciado_em TEXT, concluido_em TEXT);
                CREATE TABLE IF NOT EXISTS sessoes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    livro_id INTEGER NOT NULL REFERENCES livros(id) ON DELETE CASCADE,
                    data TEXT NOT NULL, minutos REAL NOT NULL DEFAULT 0,
                    paginas_lidas INTEGER NOT NULL DEFAULT 0,
                    pagina_final INTEGER, criado_em TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS insights (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    livro_id INTEGER REFERENCES livros(id) ON DELETE SET NULL,
                    texto TEXT NOT NULL, favorito INTEGER NOT NULL DEFAULT 0,
                    caixa INTEGER NOT NULL DEFAULT 0, proxima TEXT NOT NULL,
                    criado_em TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS config (chave TEXT PRIMARY KEY, valor TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cache_busca (chave TEXT PRIMARY KEY, json TEXT NOT NULL, criado_em TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS ix_sessoes_data ON sessoes(data);
                CREATE INDEX IF NOT EXISTS ix_insights_proxima ON insights(proxima);
                """
            )
            if "favorito" not in {r[1] for r in _conn.execute("PRAGMA table_info(livros)")}:
                _conn.execute("ALTER TABLE livros ADD COLUMN favorito INTEGER NOT NULL DEFAULT 0")
            _conn.commit()
        return _conn


def consultar(sql, params=()):
    with _lock:
        return [dict(r) for r in conectar().execute(sql, params).fetchall()]


def executar(sql, params=()):
    with _lock:
        c = conectar()
        cur = c.execute(sql, params)
        c.commit()
        return cur.lastrowid


def hoje():
    return date.today().isoformat()


def agora():
    return datetime.now().isoformat(timespec="seconds")


def _int(v, minimo=0, maximo=100000, padrao=None):
    if v in (None, ""):
        return padrao
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        raise ValueError("Numero invalido.")
    if n < minimo or n > maximo:
        raise ValueError("Numero fora do limite.")
    return n


def _texto(v, limite):
    return str(v or "").strip()[:limite]


def _data(v):
    s = str(v or hoje())[:10]
    datetime.strptime(s, "%Y-%m-%d")
    return s


# ---------------------------------------------------------------- livros
def listar_livros():
    return consultar(
        """SELECT l.*,
              COALESCE((SELECT SUM(minutos) FROM sessoes s WHERE s.livro_id = l.id), 0) AS minutos_total,
              (SELECT COUNT(*) FROM insights i WHERE i.livro_id = l.id) AS n_insights
           FROM livros l ORDER BY
              CASE l.status WHEN 'lendo' THEN 0 WHEN 'quero_ler' THEN 1 WHEN 'lido' THEN 2 ELSE 3 END,
              l.criado_em DESC"""
    )


def criar_livro(d):
    titulo = _texto(d.get("titulo"), 200)
    if not titulo:
        raise ValueError("Informe o titulo.")
    status = d.get("status", "quero_ler")
    if status not in STATUS:
        raise ValueError("Status invalido.")
    paginas = _int(d.get("paginas"), 1, 20000)
    atual = _int(d.get("pagina_atual"), 0, 20000, 0)
    capa = _texto(d.get("capa_url"), 400)
    if capa and not capa.startswith(("https://covers.openlibrary.org/", "https://books.google.com/")):
        capa = ""
    ini = agora() if status in ("lendo", "lido") else None
    fim = agora() if status == "lido" else None
    return executar(
        "INSERT INTO livros (titulo, autor, paginas, capa_url, status, pagina_atual, criado_em, iniciado_em, concluido_em)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (titulo, _texto(d.get("autor"), 200), paginas, capa, status, atual, agora(), ini, fim),
    )


def atualizar_livro(lid, d):
    atual = consultar("SELECT * FROM livros WHERE id = ?", (lid,))
    if not atual:
        raise LookupError("Livro nao encontrado.")
    livro = atual[0]
    campos = {}
    if "titulo" in d:
        t = _texto(d["titulo"], 200)
        if not t:
            raise ValueError("Informe o titulo.")
        campos["titulo"] = t
    if "autor" in d:
        campos["autor"] = _texto(d["autor"], 200)
    if "paginas" in d:
        campos["paginas"] = _int(d["paginas"], 1, 20000)
    if "pagina_atual" in d:
        campos["pagina_atual"] = _int(d["pagina_atual"], 0, 20000, 0)
    if "nota" in d:
        campos["nota"] = _int(d["nota"], 1, 5)
    if "favorito" in d:
        quer = 1 if d["favorito"] else 0
        if quer and not livro["favorito"] and consultar("SELECT COUNT(*) AS n FROM livros WHERE favorito = 1")[0]["n"] >= 3:
            raise ValueError("Você já tem 3 livros favoritos. Remova um antes de escolher outro.")
        campos["favorito"] = quer
    if "status" in d:
        if d["status"] not in STATUS:
            raise ValueError("Status invalido.")
        campos["status"] = d["status"]
        if d["status"] in ("lendo", "lido") and not livro["iniciado_em"]:
            campos["iniciado_em"] = agora()
        if d["status"] == "lido":
            campos["concluido_em"] = agora()
            if livro["paginas"]:
                campos["pagina_atual"] = livro["paginas"]
        elif livro["concluido_em"]:
            campos["concluido_em"] = None
    if campos:
        sets = ", ".join(f"{k} = ?" for k in campos)
        executar(f"UPDATE livros SET {sets} WHERE id = ?", (*campos.values(), lid))


def apagar(tabela, i):
    executar(f"DELETE FROM {tabela} WHERE id = ?", (i,))


_ultimo_pedido = 0.0
_trava_rede = threading.Lock()


def _pegar_json(url, tentativas, timeout):
    """GET em JSON com novas tentativas. Devolve (dados, None) ou (None, texto do erro).
    A Open Library pede no maximo 1 pedido por segundo para quem nao se identifica: espacamos os pedidos."""
    global _ultimo_pedido
    erro = None
    for k in range(tentativas):
        with _trava_rede:
            espera = 1.1 - (time.time() - _ultimo_pedido)
            if espera > 0:
                time.sleep(espera)
            _ultimo_pedido = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LeituraApp/1.0 (uso pessoal)"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8")), None
        except urllib.error.HTTPError as e:
            erro = f"HTTP {e.code}"
            if e.code == 429:  # limite de pedidos: respeita o Retry-After
                try:
                    time.sleep(min(float(e.headers.get("Retry-After") or 2), 5))
                except ValueError:
                    time.sleep(2)
        except urllib.error.URLError as e:
            demorou = isinstance(e.reason, (TimeoutError, socket.timeout))
            erro = "demorou demais" if demorou else f"{type(e.reason).__name__}: {e.reason}"
        except TimeoutError:
            erro = "demorou demais"
        except (OSError, ValueError) as e:
            erro = f"{type(e).__name__}: {e}"
    return None, erro


def _cache_ler(chave):
    r = consultar("SELECT json FROM cache_busca WHERE chave = ? AND criado_em >= ?",
                  (chave, (date.today() - timedelta(days=60)).isoformat()))
    return json.loads(r[0]["json"]) if r else None


def _cache_gravar(chave, saida):
    executar("INSERT INTO cache_busca (chave, json, criado_em) VALUES (?,?,?) "
             "ON CONFLICT(chave) DO UPDATE SET json = excluded.json, criado_em = excluded.criado_em",
             (chave, json.dumps(saida, ensure_ascii=False), hoje()))


def _chave_google():
    r = consultar("SELECT valor FROM config WHERE chave = 'google_books_key'")
    return r[0]["valor"] if r else ""


def _via_open_library(q, isbn, e_isbn):
    """Devolve (resultados, falha). falha e None quando a Open Library respondeu (mesmo sem resultados)."""
    saida = []
    if e_isbn:  # ISBN: endpoint direto, sem a busca por texto
        url = "https://openlibrary.org/api/books?" + urllib.parse.urlencode(
            {"bibkeys": f"ISBN:{isbn}", "format": "json", "jscmd": "data"})
        dados, falha = _pegar_json(url, tentativas=3, timeout=9)
        livro = (dados or {}).get(f"ISBN:{isbn}")
        if livro:
            saida.append({
                "titulo": livro.get("title", ""), "autor": ", ".join(a.get("name", "") for a in livro.get("authors", [])[:2]),
                "paginas": livro.get("number_of_pages"), "capa_url": (livro.get("cover") or {}).get("medium", ""),
            })
        return saida, falha
    url = "https://openlibrary.org/search.json?" + urllib.parse.urlencode(
        {"q": q, "limit": 8, "lang": "pt", "fields": "key,title,author_name,number_of_pages_median,cover_i"})
    dados, falha = _pegar_json(url, tentativas=3, timeout=9)  # a busca oscila (3 a 18 s, com falhas)
    for x in (dados or {}).get("docs", []):
        capa = f"https://covers.openlibrary.org/b/id/{x['cover_i']}-M.jpg" if x.get("cover_i") else ""
        saida.append({
            "titulo": x.get("title", ""), "autor": ", ".join(x.get("author_name", [])[:2]),
            "paginas": x.get("number_of_pages_median"), "capa_url": capa,
        })
    return saida, falha


def _via_google(q, isbn, e_isbn, chave, tentativas):
    """Google Books. Com chave (gratis) o limite de uso e bem maior; sem chave costuma dar HTTP 429."""
    params = {"q": f"isbn:{isbn}" if e_isbn else q, "maxResults": 8, "printType": "books",
              "fields": "items(volumeInfo(title,authors,pageCount,imageLinks/thumbnail))"}
    if chave:
        params["key"] = chave
    g, falha = _pegar_json("https://www.googleapis.com/books/v1/volumes?" + urllib.parse.urlencode(params),
                           tentativas=tentativas, timeout=9)
    saida = []
    for it in (g or {}).get("items", []):
        v = it.get("volumeInfo", {})
        capa = ((v.get("imageLinks") or {}).get("thumbnail") or "").replace("http://", "https://")
        saida.append({
            "titulo": v.get("title", ""), "autor": ", ".join(v.get("authors", [])[:2]),
            "paginas": v.get("pageCount") or None, "capa_url": capa,
        })
    return saida, falha


def buscar_livro_online(q):
    """Com chave do Google Books: Google primeiro, Open Library de reserva. Sem chave: o contrario.
    Buscas boas ficam guardadas no banco por 60 dias."""
    q = q.strip()
    if len(q) < 2:
        return {"resultados": [], "aviso": ""}
    chave_cache = q.lower()
    guardado = _cache_ler(chave_cache)
    if guardado:
        return {"resultados": guardado, "aviso": ""}
    isbn = re.sub(r"[\s-]", "", q)
    e_isbn = bool(re.fullmatch(r"\d{9}[\dXx]|\d{13}", isbn))
    chave = _chave_google()
    google = ("Google Books", lambda: _via_google(q, isbn, e_isbn, chave, 2 if chave else 1))
    openlib = ("Open Library", lambda: _via_open_library(q, isbn, e_isbn))
    saida, falhas, alguma_respondeu = [], [], False
    for nome, buscar in ((google, openlib) if chave else (openlib, google)):
        resultados, falha = buscar()
        if falha is None:
            alguma_respondeu = True
        else:
            falhas.append(f"{nome}: {falha}")
        if resultados:
            saida = resultados
            break
    if not saida and not alguma_respondeu:
        return {"resultados": [], "aviso": f"Não consegui buscar o livro agora ({'; '.join(falhas)}). "
                                           "Tente de novo em instantes ou preencha à mão."}
    if saida:
        _cache_gravar(chave_cache, saida)
    return {"resultados": saida, "aviso": ""}


# ---------------------------------------------------------------- sessoes e insights
def criar_insight(d):
    texto = _texto(d.get("texto"), 4000)
    if not texto:
        raise ValueError("Escreva o insight.")
    livro = _int(d.get("livro_id"), 1, 10**9)
    if livro is not None and not consultar("SELECT 1 FROM livros WHERE id = ?", (livro,)):
        raise ValueError("Livro nao encontrado.")
    proxima = (date.today() + timedelta(days=INTERVALOS[0])).isoformat()
    return executar(
        "INSERT INTO insights (livro_id, texto, favorito, caixa, proxima, criado_em) VALUES (?,?,?,?,?,?)",
        (livro, texto, 1 if d.get("favorito") else 0, 0, proxima, agora()),
    )


def listar_insights(q="", livro=None, favoritos=False):
    sql = ("SELECT i.*, l.titulo AS livro_titulo FROM insights i LEFT JOIN livros l ON l.id = i.livro_id WHERE 1=1")
    params = []
    if q.strip():
        sql += " AND (i.texto LIKE ? OR l.titulo LIKE ?)"
        params += [f"%{q.strip()}%"] * 2
    if livro:
        sql += " AND i.livro_id = ?"
        params.append(int(livro))
    if favoritos:
        sql += " AND i.favorito = 1"
    return consultar(sql + " ORDER BY i.criado_em DESC LIMIT 500", params)


def atualizar_insight(iid, d):
    if not consultar("SELECT 1 FROM insights WHERE id = ?", (iid,)):
        raise LookupError("Insight nao encontrado.")
    if "texto" in d:
        t = _texto(d["texto"], 4000)
        if not t:
            raise ValueError("Escreva o insight.")
        executar("UPDATE insights SET texto = ? WHERE id = ?", (t, iid))
    if "favorito" in d:
        executar("UPDATE insights SET favorito = ? WHERE id = ?", (1 if d["favorito"] else 0, iid))


def criar_sessao(d):
    lid = _int(d.get("livro_id"), 1, 10**9)
    livros = consultar("SELECT * FROM livros WHERE id = ?", (lid,)) if lid else []
    if not livros:
        raise ValueError("Escolha o livro.")
    livro = livros[0]
    minutos = float(d.get("minutos") or 0)
    if minutos < 0 or minutos > 1440:
        raise ValueError("Minutos invalidos.")
    final = _int(d.get("pagina_final"), 0, 20000)
    lidas = _int(d.get("paginas_lidas"), 0, 20000, 0)
    if final is not None:
        lidas = max(0, final - livro["pagina_atual"])
    else:
        final = livro["pagina_atual"] + lidas
    if minutos <= 0 and lidas <= 0 and not _texto(d.get("insight"), 10):
        raise ValueError("Informe os minutos, as paginas ou um insight.")
    sid = executar(
        "INSERT INTO sessoes (livro_id, data, minutos, paginas_lidas, pagina_final, criado_em) VALUES (?,?,?,?,?,?)",
        (lid, _data(d.get("data")), round(minutos, 1), lidas, final, agora()),
    )
    novo = {"pagina_atual": final}
    if livro["status"] in ("quero_ler", "abandonado"):
        novo["status"] = "lendo"
    if livro["paginas"] and final >= livro["paginas"]:
        novo["status"] = "lido"
    atualizar_livro(lid, novo)
    if _texto(d.get("insight"), 10):
        criar_insight({"livro_id": lid, "texto": d["insight"]})
    return sid


def listar_sessoes(livro=None, limite=40):
    sql = "SELECT s.*, l.titulo AS livro_titulo FROM sessoes s JOIN livros l ON l.id = s.livro_id"
    params = []
    if livro:
        sql += " WHERE s.livro_id = ?"
        params.append(int(livro))
    return consultar(sql + " ORDER BY s.data DESC, s.id DESC LIMIT ?", (*params, limite))


# ---------------------------------------------------------------- revisao espacada
def revisao_pendente():
    return consultar(
        "SELECT i.*, l.titulo AS livro_titulo, l.autor AS livro_autor FROM insights i"
        " LEFT JOIN livros l ON l.id = i.livro_id WHERE i.proxima <= ? ORDER BY i.proxima, i.id LIMIT 30",
        (hoje(),),
    )


def responder_revisao(iid, lembrou):
    r = consultar("SELECT caixa FROM insights WHERE id = ?", (iid,))
    if not r:
        raise LookupError("Insight nao encontrado.")
    caixa = min(r[0]["caixa"] + 1, len(INTERVALOS) - 1) if lembrou else 0
    proxima = (date.today() + timedelta(days=INTERVALOS[caixa])).isoformat()
    executar("UPDATE insights SET caixa = ?, proxima = ? WHERE id = ?", (caixa, proxima, iid))
    return proxima


# ---------------------------------------------------------------- config, relatorio, exportar, backup
def ler_config():
    cfg = {r["chave"]: r["valor"] for r in consultar("SELECT chave, valor FROM config")}
    try:
        meta = int(cfg.get("meta_semanal_min", 0))
    except ValueError:
        meta = 0
    chave = cfg.get("google_books_key", "")
    try:
        diaria = int(cfg.get("meta_diaria_min", 30))
    except ValueError:
        diaria = 30
    return {"meta_semanal_min": meta, "meta_diaria_min": diaria, "perfil_nome": cfg.get("perfil_nome", ""),
            "backup_ultimo": cfg.get("backup_ultimo"),
            "google_key_definida": bool(chave), "google_key_final": chave[-4:] if chave else ""}


def gravar_config(chave, valor):
    executar("INSERT INTO config (chave, valor) VALUES (?, ?) ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor",
             (chave, str(valor)))


def salvar_config(d):
    if "meta_semanal_min" in d:
        gravar_config("meta_semanal_min", _int(d["meta_semanal_min"], 0, 10080, 0))
    if "meta_diaria_min" in d:
        gravar_config("meta_diaria_min", _int(d["meta_diaria_min"], 0, 1440, 0))
    if "perfil_nome" in d:
        gravar_config("perfil_nome", _texto(d["perfil_nome"], 40))
    if "google_books_key" in d:
        k = str(d["google_books_key"] or "").strip()
        if not k:
            executar("DELETE FROM config WHERE chave = 'google_books_key'")
        elif re.fullmatch(r"[A-Za-z0-9_\-]{20,80}", k):
            gravar_config("google_books_key", k)
        else:
            raise ValueError("Chave inválida: use só letras, números, _ e - (a chave do Google tem cerca de 39 caracteres).")
    return ler_config()


def _sequencia(dias_com_leitura, ref):
    """Dias seguidos com leitura; se hoje ainda nao leu, conta a partir de ontem (nao zera no meio do dia)."""
    d = ref if ref.isoformat() in dias_com_leitura else ref - timedelta(days=1)
    n = 0
    while d.isoformat() in dias_com_leitura:
        n += 1
        d -= timedelta(days=1)
    return n


def relatorio(periodo, ref=None):
    ref = ref or date.today()
    if periodo == "ano":
        meses = []
        y, m = ref.year, ref.month
        for _ in range(12):
            meses.append((y, m))
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        meses.reverse()
        inicio = date(meses[0][0], meses[0][1], 1)
        serie = {f"{a}-{b:02d}": {"rotulo": f"{b:02d}/{str(a)[2:]}", "minutos": 0, "paginas": 0} for a, b in meses}
        chave = lambda dia: dia[:7]
    else:
        dias = 7 if periodo == "semana" else 30
        inicio = ref - timedelta(days=dias - 1)
        serie = {}
        for k in range(dias):
            x = inicio + timedelta(days=k)
            serie[x.isoformat()] = {"rotulo": x.strftime("%d/%m"), "minutos": 0, "paginas": 0}
        chave = lambda dia: dia
    sess = consultar("SELECT data, minutos, paginas_lidas FROM sessoes WHERE data >= ? AND data <= ?",
                     (inicio.isoformat(), ref.isoformat()))
    tot_min = tot_pag = 0
    dias_lidos = set()
    ritmo_min = ritmo_pag = 0
    for s in sess:
        k = chave(s["data"])
        if k in serie:
            serie[k]["minutos"] += s["minutos"]
            serie[k]["paginas"] += s["paginas_lidas"]
        tot_min += s["minutos"]
        tot_pag += s["paginas_lidas"]
        dias_lidos.add(s["data"])
        if s["minutos"] > 0 and s["paginas_lidas"] > 0:
            ritmo_min += s["minutos"]
            ritmo_pag += s["paginas_lidas"]
    lidos = consultar("SELECT COUNT(*) AS n FROM livros WHERE status = 'lido' AND substr(concluido_em,1,10) >= ?"
                      " AND substr(concluido_em,1,10) <= ?", (inicio.isoformat(), ref.isoformat()))[0]["n"]
    todos = {r["data"] for r in consultar("SELECT DISTINCT data FROM sessoes")}
    segunda = ref - timedelta(days=ref.weekday())
    sem_min = consultar("SELECT COALESCE(SUM(minutos),0) AS m FROM sessoes WHERE data >= ? AND data <= ?",
                        (segunda.isoformat(), ref.isoformat()))[0]["m"]
    ant_ini = date(inicio.year - 1, inicio.month, 1) if periodo == "ano" else inicio - timedelta(days=dias)
    return {
        "anterior": _totais(ant_ini, inicio - timedelta(days=1)),
        "periodo": periodo, "minutos": round(tot_min), "paginas": tot_pag, "sessoes": len(sess),
        "dias_com_leitura": len(dias_lidos), "livros_concluidos": lidos,
        "ritmo_pag_por_hora": round(ritmo_pag / ritmo_min * 60, 1) if ritmo_min else None,
        "sequencia": _sequencia(todos, ref), "serie": list(serie.values()),
        "meta_semanal_min": ler_config()["meta_semanal_min"], "minutos_semana_atual": round(sem_min),
    }


DIAS_ABREV = ("Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom")


def _totais(ini, fim):
    r = consultar(
        "SELECT COALESCE(SUM(minutos),0) AS m, COALESCE(SUM(paginas_lidas),0) AS p, COUNT(*) AS n,"
        " COUNT(DISTINCT data) AS d FROM sessoes WHERE data >= ? AND data <= ?", (ini.isoformat(), fim.isoformat()))[0]
    lidos = consultar("SELECT COUNT(*) AS n FROM livros WHERE status = 'lido' AND substr(concluido_em,1,10) >= ?"
                      " AND substr(concluido_em,1,10) <= ?", (ini.isoformat(), fim.isoformat()))[0]["n"]
    return {"minutos": round(r["m"]), "paginas": r["p"], "sessoes": r["n"], "dias_com_leitura": r["d"], "livros_concluidos": lidos}


def painel_inicio(ref=None, mes=None):
    """Tela inicial: tempo de hoje e da semana contra as metas, faixa da semana, calendario do mes e livros em andamento."""
    ref = ref or date.today()
    cfg = ler_config()
    diaria = cfg["meta_diaria_min"]
    semanal = cfg["meta_semanal_min"] or diaria * 7
    if mes:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mes):
            raise ValueError("Mes invalido.")
        ano, m = int(mes[:4]), int(mes[5:7])
    else:
        ano, m = ref.year, ref.month
    primeiro = date(ano, m, 1)
    ultimo = (date(ano + (m == 12), m % 12 + 1, 1)) - timedelta(days=1)
    segunda = ref - timedelta(days=ref.weekday())
    de, ate = min(segunda, primeiro), max(segunda + timedelta(days=6), ultimo)
    por_dia = {r["data"]: r for r in consultar(
        "SELECT data, SUM(minutos) AS minutos, COUNT(*) AS n FROM sessoes WHERE data >= ? AND data <= ? GROUP BY data",
        (de.isoformat(), ate.isoformat()))}

    def dia(d):
        r = por_dia.get(d.isoformat())
        mins = round(r["minutos"]) if r else 0
        return {"data": d.isoformat(), "numero": d.day, "minutos": mins, "leu": bool(r), "hoje": d == ref,
                "futuro": d > ref, "meta_batida": bool(diaria and mins >= diaria)}

    semana = []
    for k in range(7):
        x = dia(segunda + timedelta(days=k))
        x["rotulo"] = DIAS_ABREV[k]
        semana.append(x)
    dias_mes = [dia(primeiro + timedelta(days=k)) for k in range((ultimo - primeiro).days + 1)]
    todos = {r["data"] for r in consultar("SELECT DISTINCT data FROM sessoes")}
    cont = consultar(
        "SELECT l.*, COALESCE(MAX(s.data), '') AS ultima FROM livros l LEFT JOIN sessoes s ON s.livro_id = l.id"
        " WHERE l.status = 'lendo' GROUP BY l.id ORDER BY ultima DESC, l.id DESC LIMIT 3")
    return {
        "nome": cfg["perfil_nome"], "hoje_min": next((x["minutos"] for x in semana if x["hoje"]), 0),
        "semana_min": sum(x["minutos"] for x in semana), "meta_diaria_min": diaria, "meta_semanal_min": semanal,
        "semana": semana, "sequencia": _sequencia(todos, ref), "continue": cont,
        "mes": {"ano": ano, "mes": m, "dias": dias_mes, "primeiro_dia_semana": (primeiro.weekday() + 1) % 7,
                "dias_com_leitura": sum(1 for x in dias_mes if x["leu"]), "metas_batidas": sum(1 for x in dias_mes if x["meta_batida"])},
    }


def _melhor_sequencia(dias):
    melhor = atual = 0
    anterior = None
    for d in sorted(dias):
        x = date.fromisoformat(d)
        atual = atual + 1 if anterior and x - anterior == timedelta(days=1) else 1
        melhor = max(melhor, atual)
        anterior = x
    return melhor


CONQUISTAS = (  # (id, titulo, descricao, icone, metrica, alvo)
    ("primeira", "Primeira sessão", "Registrar a primeira leitura", "bi-flag", "sessoes", 1),
    ("seq3", "Pegando o ritmo", "3 dias seguidos lendo", "bi-fire", "melhor_sequencia", 3),
    ("seq7", "Semana inteira", "7 dias seguidos lendo", "bi-calendar-check", "melhor_sequencia", 7),
    ("seq30", "Hábito formado", "30 dias seguidos lendo", "bi-gem", "melhor_sequencia", 30),
    ("pag100", "Primeiras 100", "Ler 100 páginas", "bi-file-earmark-text", "paginas", 100),
    ("pag1000", "Mil páginas", "Ler 1.000 páginas", "bi-journals", "paginas", 1000),
    ("pag5000", "Maratonista", "Ler 5.000 páginas", "bi-trophy", "paginas", 5000),
    ("h10", "10 horas", "10 horas de leitura", "bi-hourglass-split", "horas", 10),
    ("h50", "50 horas", "50 horas de leitura", "bi-clock-history", "horas", 50),
    ("livro1", "Primeiro livro", "Concluir um livro", "bi-book", "livros_lidos", 1),
    ("livro5", "Cinco livros", "Concluir 5 livros", "bi-bookshelf", "livros_lidos", 5),
    ("livro12", "Um por mês", "Concluir 12 livros", "bi-award", "livros_lidos", 12),
    ("ins10", "Pensador", "Guardar 10 insights", "bi-lightbulb", "insights", 10),
    ("ins50", "Mente afiada", "Guardar 50 insights", "bi-stars", "insights", 50),
    ("meta1", "Meta do dia", "Bater a meta diária uma vez", "bi-bullseye", "metas_batidas", 1),
    ("meta20", "Constância", "Bater a meta diária 20 vezes", "bi-graph-up-arrow", "metas_batidas", 20),
)


def perfil(ref=None):
    ref = ref or date.today()
    cfg = ler_config()
    t = consultar("SELECT COALESCE(SUM(minutos),0) AS m, COALESCE(SUM(paginas_lidas),0) AS p, COUNT(*) AS n,"
                  " COUNT(DISTINCT data) AS d FROM sessoes")[0]
    dias = {r["data"] for r in consultar("SELECT DISTINCT data FROM sessoes")}
    diaria = cfg["meta_diaria_min"]
    metas = (consultar("SELECT COUNT(*) AS n FROM (SELECT data FROM sessoes GROUP BY data HAVING SUM(minutos) >= ?)",
                       (diaria,))[0]["n"] if diaria else 0)
    n = lambda sql: consultar(sql)[0]["n"]
    met = {
        "sessoes": t["n"], "paginas": t["p"], "horas": t["m"] / 60, "melhor_sequencia": _melhor_sequencia(dias),
        "livros_lidos": n("SELECT COUNT(*) AS n FROM livros WHERE status = 'lido'"),
        "insights": n("SELECT COUNT(*) AS n FROM insights"), "metas_batidas": metas,
    }
    conquistas = []
    for cid, titulo, desc, icone, chave, alvo in CONQUISTAS:
        v = met[chave]
        conquistas.append({"id": cid, "titulo": titulo, "descricao": desc, "icone": icone,
                           "atual": round(min(v, alvo), 1), "alvo": alvo, "obtida": v >= alvo})
    return {
        "nome": cfg["perfil_nome"], "livros": n("SELECT COUNT(*) AS n FROM livros"), "livros_lidos": met["livros_lidos"],
        "livros_lendo": n("SELECT COUNT(*) AS n FROM livros WHERE status = 'lendo'"),
        "minutos": round(t["m"]), "sessoes": t["n"], "dias_ativos": t["d"], "paginas": t["p"],
        "horas": round(t["m"] / 60, 1), "media_sessao_min": round(t["m"] / t["n"]) if t["n"] else 0,
        "insights": met["insights"], "sequencia": _sequencia(dias, ref), "melhor_sequencia": met["melhor_sequencia"],
        "favoritos": consultar("SELECT * FROM livros WHERE favorito = 1 ORDER BY id LIMIT 3"),
        "conquistas": conquistas,
    }


def exportar_markdown():
    linhas = ["# Meus insights de leitura", ""]
    livros = consultar("SELECT id, titulo, autor FROM livros ORDER BY titulo")
    n = 0
    for l in livros:
        ins = consultar("SELECT texto, criado_em FROM insights WHERE livro_id = ? ORDER BY criado_em", (l["id"],))
        if not ins:
            continue
        linhas.append(f"## {l['titulo']}" + (f" - {l['autor']}" if l["autor"] else ""))
        linhas.append("")
        for i in ins:
            linhas.append(f"- ({i['criado_em'][:10]}) {' '.join(i['texto'].split())}")
            n += 1
        linhas.append("")
    soltos = consultar("SELECT texto, criado_em FROM insights WHERE livro_id IS NULL ORDER BY criado_em")
    if soltos:
        linhas += ["## Sem livro", ""] + [f"- ({i['criado_em'][:10]}) {' '.join(i['texto'].split())}" for i in soltos] + [""]
        n += len(soltos)
    return "\n".join(linhas) + "\n", n


def fazer_backup(dia=None):
    """Copia consistente do banco (API de backup do SQLite) em dados/backups; guarda as ultimas 8."""
    dia = dia or date.today()
    BACKUPS.mkdir(parents=True, exist_ok=True)
    destino = BACKUPS / f"leitura_{dia.isoformat()}.db"
    tmp = destino.with_suffix(".tmp")
    with _lock:
        origem = conectar()
        copia = sqlite3.connect(tmp)
        try:
            origem.backup(copia)
        finally:
            copia.close()
    os.replace(tmp, destino)
    for antigo in sorted(BACKUPS.glob("leitura_*.db"))[:-BACKUPS_GUARDAR]:
        try:
            antigo.unlink()
        except OSError:
            pass
    gravar_config("backup_ultimo", dia.isoformat())
    return destino


def backup_pendente(ultimo, ref):
    try:
        return not ultimo or (ref - date.fromisoformat(ultimo)).days >= 7
    except ValueError:
        return True


def _loop_tarefas():
    while True:
        try:
            if consultar("SELECT 1 FROM livros LIMIT 1") and backup_pendente(ler_config()["backup_ultimo"], date.today()):
                fazer_backup()
        except Exception:
            pass
        time.sleep(600)


# ---------------------------------------------------------------- servidor
class Handler(BaseHTTPRequestHandler):
    server_version = "Leitura"

    def log_message(self, *a):
        pass

    def _hosts(self):
        return {f"127.0.0.1:{PORTA}", f"localhost:{PORTA}"}

    def _origem_ok(self):
        if self.headers.get("Host") not in self._hosts():
            return False
        origem = self.headers.get("Origin")
        return not origem or origem in {f"http://{h}" for h in self._hosts()}

    def _json(self, obj, status=200):
        corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def _corpo(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_CORPO:
            raise ValueError("Corpo grande demais.")
        dados = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(dados, dict):
            raise ValueError("Corpo invalido.")
        return dados

    def do_GET(self):
        self._despachar("GET")

    def do_POST(self):
        self._despachar("POST")

    def do_PUT(self):
        self._despachar("PUT")

    def do_DELETE(self):
        self._despachar("DELETE")

    def _despachar(self, metodo):
        if not self._origem_ok():
            return self._json({"erro": "origem"}, 403)
        url = urllib.parse.urlparse(self.path)
        rota, qs = url.path, urllib.parse.parse_qs(url.query)
        if metodo == "GET" and not rota.startswith("/api/"):
            if rota == "/":
                return self._arquivo(APP_DIR / "index.html", "text/html; charset=utf-8")
            if rota.startswith("/static/"):
                return self._estatico(rota[len("/static/"):])
            if rota.startswith("/capa/") and rota[6:].isdigit():
                try:
                    corpo, tipo = capa_local(int(rota[6:]))
                except LookupError as e:
                    return self._json({"erro": str(e)}, 404)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(corpo)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(corpo)
                return
            if rota == "/favicon.ico":
                return self._estatico("icone.ico")
            if rota == "/_abrir":
                threading.Thread(target=_abrir_janela, daemon=True).start()
                return self._json({"ok": True})
            return self._json({"erro": "nao encontrado"}, 404)
        try:
            dados = self._corpo() if metodo in ("POST", "PUT") else {}
            q = lambda k: (qs.get(k) or [""])[0]
            resultado = self._api(metodo, rota, q, dados)
        except LookupError as e:
            return self._json({"erro": str(e)}, 404)
        except (ValueError, TypeError) as e:
            return self._json({"erro": str(e) or "Dados invalidos."}, 400)
        except sqlite3.Error as e:
            return self._json({"erro": f"Erro no banco: {e}"}, 500)
        except OSError as e:
            return self._json({"erro": f"Falha ao gravar: {e}"}, 500)
        if resultado is None:
            return self._json({"erro": "nao encontrado"}, 404)
        if isinstance(resultado, tuple):  # (nome_arquivo, texto) para download
            return self._baixar(*resultado)
        return self._json(resultado)

    def _api(self, metodo, rota, q, dados):
        m_id, m_rev = RE_ID.match(rota), RE_REV.match(rota)
        if metodo == "GET":
            if rota == "/api/livros":
                return listar_livros()
            if rota == "/api/busca-livro":
                return buscar_livro_online(q("q"))
            if rota == "/api/sessoes":
                return listar_sessoes(q("livro") or None)
            if rota == "/api/insights":
                return listar_insights(q("q"), q("livro") or None, q("fav") == "1")
            if rota == "/api/revisao":
                return revisao_pendente()
            if rota == "/api/relatorio":
                p = q("periodo") or "semana"
                if p not in ("semana", "mes", "ano"):
                    raise ValueError("Periodo invalido.")
                return relatorio(p)
            if rota == "/api/config":
                return ler_config()
            if rota == "/api/inicio":
                return painel_inicio(mes=q("mes") or None)
            if rota == "/api/perfil":
                return perfil()
            if rota == "/api/exportar":
                texto, n = exportar_markdown()
                if n == 0:
                    raise LookupError("Ainda nao ha insights para exportar.")
                return ("insights_de_leitura.md", texto)
        elif metodo == "POST":
            if rota == "/api/livros":
                return {"id": criar_livro(dados)}
            if rota == "/api/sessoes":
                return {"id": criar_sessao(dados)}
            if rota == "/api/insights":
                return {"id": criar_insight(dados)}
            if m_rev:
                return {"proxima": responder_revisao(int(m_rev.group(1)), bool(dados.get("lembrou")))}
            if rota == "/api/config":
                return salvar_config(dados)
            if rota == "/api/backup":
                destino = fazer_backup()
                return {"arquivo": destino.name, "pasta": str(BACKUPS), "backup_ultimo": hoje()}
        elif metodo == "PUT" and m_id:
            i = int(m_id.group(2))
            (atualizar_livro if m_id.group(1) == "livros" else atualizar_insight)(i, dados)
            return {"ok": True}
        elif metodo == "DELETE" and m_id:
            apagar(m_id.group(1), int(m_id.group(2)))
            return {"ok": True}
        return None

    def _baixar(self, nome, texto):
        corpo = texto.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/markdown; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{nome}"')
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _estatico(self, rel):
        base = (APP_DIR / "static").resolve()
        alvo = (base / rel).resolve()
        tipo = TIPOS.get(alvo.suffix.lower())
        if tipo is None or base not in alvo.parents or not alvo.is_file():
            return self._json({"erro": "nao encontrado"}, 404)
        return self._arquivo(alvo, tipo)

    def _arquivo(self, caminho, tipo):
        try:
            corpo = caminho.read_bytes()
        except OSError:
            return self._json({"erro": "arquivo ausente"}, 404)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)



# ---------------------------------------------------------------- capas locais (para a Estante 3D)
def _tipo_imagem(b):
    if b[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp", "image/webp"
    if b[:4] == b"GIF8":
        return "gif", "image/gif"
    return None, None


def capa_local(livro_id):
    """Devolve (bytes, content_type) da capa do livro, baixando uma vez e guardando em dados/capas.
    So baixa a URL ja gravada no proprio livro (nunca uma URL vinda da requisicao)."""
    import hashlib
    with _lock:
        r = conectar().execute("SELECT capa_url FROM livros WHERE id = ?", (livro_id,)).fetchone()
    if not r:
        raise LookupError("Livro nao encontrado.")
    url = (r["capa_url"] or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise LookupError("Sem capa.")
    pasta = DADOS / "capas"
    pasta.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    for f in pasta.glob(f"{livro_id}_{h}.*"):
        _, tipo = _tipo_imagem(f.read_bytes()[:16])
        if tipo:
            return f.read_bytes(), tipo
    req = urllib.request.Request(url, headers={"User-Agent": "LeituraApp/1.0 (uso pessoal)"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            corpo = resp.read(3_000_001)
    except (urllib.error.URLError, OSError):
        raise LookupError("Capa indisponivel.")
    ext, tipo = _tipo_imagem(corpo)
    if not tipo or len(corpo) > 3_000_000 or len(corpo) < 1500:   # 1500: Open Library devolve um gif 1x1 quando nao ha capa
        raise LookupError("Capa invalida.")
    for velho in pasta.glob(f"{livro_id}_*"):
        try:
            velho.unlink()
        except OSError:
            pass
    (pasta / f"{livro_id}_{h}.{ext}").write_bytes(corpo)
    return corpo, tipo


class Servidor(ThreadingHTTPServer):
    allow_reuse_address = False  # no Windows, True permitiria duas instancias na mesma porta
    daemon_threads = True


def criar_servidor():
    try:
        return Servidor(("127.0.0.1", PORTA), Handler)
    except OSError:
        return None


# ---------------------------------------------------------------- janela (Windows)
def _achar_edge():
    candidatos = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
    ]
    return next((c for c in candidatos if os.path.exists(c)), None)


def _janela_existente():
    if not IS_WIN:
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    achado = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value != "Chrome_WidgetWin_1":
            return True
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        if buf.value.startswith(TITULO):
            achado.append(hwnd)
            return False
        return True

    user32.EnumWindows(cb, 0)
    return achado[0] if achado else None


def abrir_janela():
    hwnd = _janela_existente()
    if hwnd:
        import ctypes

        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return
    url = f"http://127.0.0.1:{PORTA}/"
    exe = _achar_edge()
    if exe:
        PERFIL_EDGE.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([
            exe, f"--app={url}", f"--user-data-dir={PERFIL_EDGE}",
            "--window-size=1180,800", "--no-first-run", "--no-default-browser-check",
        ])
    else:
        import webbrowser
        webbrowser.open(url)


# ---------------------------------------------------------------- iniciar com o Windows e atalho global
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_NOME = "Leitura"


def _comando_inicio():
    py = Path(sys.executable)
    pyw = py.with_name("pythonw.exe")
    exe = pyw if pyw.exists() else py
    return f'"{exe}" "{Path(__file__).resolve()}" --minimizado'


def inicio_ativo():
    if not IS_WIN:
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            winreg.QueryValueEx(k, _RUN_NOME)
            return True
    except OSError:
        return False


def definir_inicio(ativo):
    if not IS_WIN:
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if ativo:
            winreg.SetValueEx(k, _RUN_NOME, 0, winreg.REG_SZ, _comando_inicio())
        else:
            try:
                winreg.DeleteValue(k, _RUN_NOME)
            except OSError:
                pass


def _thread_atalho(callback):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, WM_HOTKEY = 0x1, 0x2, 0x4000, 0x0312
    if not user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("L")):
        return  # atalho ja em uso por outro programa
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == WM_HOTKEY:
            callback()


# ---------------------------------------------------------------- bandeja
def _icone():
    """Livro aberto em azul, desenhado no codigo (sem arquivo de imagem)."""
    from PIL import Image, ImageDraw

    esc = 8
    S = lambda v: int(round(v * esc))
    AZUL, AZUL_ESC, CREME, TINTA = (59, 130, 246, 255), (30, 78, 160, 255), (255, 250, 240, 255), (30, 58, 110, 255)
    img = Image.new("RGBA", (64 * esc, 64 * esc), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((S(4), S(10), S(60), S(54)), radius=S(6), fill=AZUL_ESC)
    d.polygon([(S(10), S(15)), (S(30), S(19)), (S(30), S(50)), (S(10), S(46))], fill=CREME)
    d.polygon([(S(54), S(15)), (S(34), S(19)), (S(34), S(50)), (S(54), S(46))], fill=CREME)
    for y in (24, 30, 36):
        d.line([(S(14), S(y)), (S(26), S(y + 1.5))], fill=AZUL, width=S(2))
        d.line([(S(50), S(y)), (S(38), S(y + 1.5))], fill=AZUL, width=S(2))
    d.line([(S(32), S(18)), (S(32), S(51))], fill=TINTA, width=S(2))
    return img.resize((64, 64), Image.LANCZOS)


def rodar_bandeja(servidor):
    import pystray

    def sair(icon, item):
        icon.stop()
        servidor.shutdown()

    menu = pystray.Menu(
        pystray.MenuItem("Abrir Leitura", lambda i, it: abrir_janela(), default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Iniciar com o Windows", lambda i, it: definir_inicio(not inicio_ativo()),
                         checked=lambda it: inicio_ativo()),
        pystray.MenuItem("Sair", sair),
    )
    pystray.Icon("leitura", _icone(), "Leitura (Ctrl+Alt+L)", menu).run()


def _registrar_erros():
    """Guarda erros e saidas do app em dados\\erro.log (o pythonw nao tem console, entao falhas somem em silencio)."""
    import atexit
    import faulthandler
    import traceback
    try:
        DADOS.mkdir(parents=True, exist_ok=True)
        log = DADOS / "erro.log"
        if log.exists() and log.stat().st_size > 200_000:
            log.replace(DADOS / "erro.log.antigo")
        arq = open(log, "a", buffering=1, encoding="utf-8")
    except OSError:
        return
    arq.write(f"\n[{agora()}] iniciou (pid {os.getpid()})\n")
    faulthandler.enable(arq)

    def gravar(tipo, valor, tb, quem):
        arq.write(f"[{agora()}] erro em {quem}:\n" + "".join(traceback.format_exception(tipo, valor, tb)))
    sys.excepthook = lambda t, v, tb: gravar(t, v, tb, "programa")
    threading.excepthook = lambda a: gravar(a.exc_type, a.exc_value, a.exc_traceback, a.thread.name if a.thread else "thread")
    atexit.register(lambda: arq.write(f"[{agora()}] saiu normalmente (pid {os.getpid()})\n"))


def main():
    _registrar_erros()
    global _abrir_janela
    servidor = criar_servidor()
    if servidor is None:
        try:  # ja existe uma instancia: so pede para ela abrir a janela
            urllib.request.urlopen(f"http://127.0.0.1:{PORTA}/_abrir", timeout=3)
        except OSError:
            pass
        return
    conectar()
    if "--sem-bandeja" in sys.argv:
        print(f"Leitura em http://127.0.0.1:{PORTA}/")
        try:
            servidor.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    _abrir_janela = abrir_janela
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    if not consultar("SELECT 1 FROM config WHERE chave = 'inicio_configurado'"):
        try:
            definir_inicio(True)  # primeira execucao: liga o inicio com o Windows (da para desligar na bandeja)
        except OSError:
            pass
        gravar_config("inicio_configurado", 1)
    threading.Thread(target=_loop_tarefas, daemon=True).start()
    if IS_WIN:
        threading.Thread(target=_thread_atalho, args=(abrir_janela,), daemon=True).start()
    if "--minimizado" not in sys.argv:
        abrir_janela()
    rodar_bandeja(servidor)


if __name__ == "__main__":
    main()
