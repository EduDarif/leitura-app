"""Testes do Leitura (usa uma pasta temporaria; nao mexe nos seus dados).

Rodar:  python testes.py
"""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta

_tmp = tempfile.mkdtemp(prefix="leitura_teste_")
os.environ["LEITURA_DADOS"] = _tmp
os.environ["LEITURA_PORTA"] = "47699"

import leitura  # noqa: E402


def chamar(metodo, caminho, corpo=None, origem=None):
    req = urllib.request.Request(f"http://127.0.0.1:47699{caminho}", method=metodo,
                                 data=json.dumps(corpo).encode() if corpo is not None else None,
                                 headers={"Content-Type": "application/json"})
    if origem:
        req.add_header("Origin", origem)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "null")


class TestLeitura(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = leitura.criar_servidor()
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_1_livro_e_sessao(self):
        st, r = chamar("POST", "/api/livros", {"titulo": "Livro A", "autor": "Fulano", "paginas": 200, "status": "lendo"})
        self.assertEqual(st, 200)
        lid = r["id"]
        st, _ = chamar("POST", "/api/livros", {"titulo": ""})
        self.assertEqual(st, 400)
        st, _ = chamar("POST", "/api/sessoes", {"livro_id": lid, "minutos": 30, "pagina_final": 50, "insight": "Ideia boa"})
        self.assertEqual(st, 200)
        livro = [l for l in chamar("GET", "/api/livros")[1] if l["id"] == lid][0]
        self.assertEqual(livro["pagina_atual"], 50)
        self.assertEqual(livro["minutos_total"], 30)
        self.assertEqual(livro["n_insights"], 1)
        # terminar o livro marca como lido
        chamar("POST", "/api/sessoes", {"livro_id": lid, "minutos": 60, "pagina_final": 200})
        livro = [l for l in chamar("GET", "/api/livros")[1] if l["id"] == lid][0]
        self.assertEqual(livro["status"], "lido")
        self.assertIsNotNone(livro["concluido_em"])
        st, _ = chamar("POST", "/api/sessoes", {"livro_id": lid})
        self.assertEqual(st, 400)  # sem minutos, paginas nem insight

    def test_2_revisao_espacada(self):
        _, r = chamar("POST", "/api/insights", {"texto": "Lembrar disto"})
        iid = r["id"]
        self.assertEqual([i for i in chamar("GET", "/api/revisao")[1] if i["id"] == iid], [])  # so amanha
        leitura.executar("UPDATE insights SET proxima = ? WHERE id = ?", (date.today().isoformat(), iid))
        self.assertTrue([i for i in chamar("GET", "/api/revisao")[1] if i["id"] == iid])
        _, r = chamar("POST", f"/api/revisao/{iid}", {"lembrou": True})
        self.assertEqual(r["proxima"], (date.today() + timedelta(days=leitura.INTERVALOS[1])).isoformat())
        _, r = chamar("POST", f"/api/revisao/{iid}", {"lembrou": False})
        self.assertEqual(r["proxima"], (date.today() + timedelta(days=leitura.INTERVALOS[0])).isoformat())

    def test_3_relatorio_e_sequencia(self):
        rel = chamar("GET", "/api/relatorio?periodo=semana")[1]
        self.assertEqual(len(rel["serie"]), 7)
        self.assertGreaterEqual(rel["minutos"], 90)
        self.assertGreaterEqual(rel["sequencia"], 1)
        self.assertEqual(len(chamar("GET", "/api/relatorio?periodo=ano")[1]["serie"]), 12)
        self.assertEqual(len(chamar("GET", "/api/relatorio?periodo=mes")[1]["serie"]), 30)
        self.assertEqual(chamar("GET", "/api/relatorio?periodo=x")[0], 400)
        dias = {"2026-11-27", "2026-11-28"}
        self.assertEqual(leitura._sequencia(dias, date(2026, 11, 29)), 2)  # hoje ainda sem leitura nao zera
        self.assertEqual(leitura._sequencia(dias, date(2026, 12, 5)), 0)

    def test_4_seguranca(self):
        self.assertEqual(chamar("POST", "/api/livros", {"titulo": "X"}, origem="http://evil.example")[0], 403)
        st, _ = chamar("POST", "/api/livros", {"titulo": "Capa", "capa_url": "http://evil.example/x.jpg"})
        self.assertEqual(st, 200)
        capa = [l for l in chamar("GET", "/api/livros")[1] if l["titulo"] == "Capa"][0]["capa_url"]
        self.assertEqual(capa, "")  # so aceita capas da Open Library
        req = urllib.request.Request("http://127.0.0.1:47699/static/../leitura.py")
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(req, timeout=5)

    def test_5_config_exportar_backup(self):
        self.assertEqual(chamar("POST", "/api/config", {"meta_semanal_min": 120})[1]["meta_semanal_min"], 120)
        self.assertEqual(chamar("POST", "/api/config", {"meta_semanal_min": -5})[0], 400)
        b = chamar("POST", "/api/backup", {})[1]
        self.assertTrue(os.path.exists(os.path.join(_tmp, "backups", b["arquivo"])))
        with urllib.request.urlopen("http://127.0.0.1:47699/api/exportar", timeout=5) as r:
            texto = r.read().decode("utf-8")
        self.assertIn("Ideia boa", texto)

    def test_6_apagar(self):
        _, r = chamar("POST", "/api/livros", {"titulo": "Apagar"})
        lid = r["id"]
        chamar("POST", "/api/sessoes", {"livro_id": lid, "minutos": 5})
        self.assertEqual(chamar("DELETE", f"/api/livros/{lid}")[0], 200)
        self.assertFalse([l for l in chamar("GET", "/api/livros")[1] if l["id"] == lid])
        self.assertFalse(leitura.consultar("SELECT 1 FROM sessoes WHERE livro_id = ?", (lid,)))


class TestBuscaOnline(unittest.TestCase):
    """A busca de livros usa a internet; aqui a rede e simulada para testar o plano B."""

    def setUp(self):
        self.original = leitura._pegar_json
        leitura.executar("DELETE FROM cache_busca")

    def tearDown(self):
        leitura._pegar_json = self.original

    def test_google_books_quando_open_library_falha(self):
        def falso(url, tentativas, timeout):
            if "openlibrary" in url:
                return None, "URLError: sem rede"
            return {"items": [{"volumeInfo": {"title": "Livro GB", "authors": ["Autora"], "pageCount": 123,
                                              "imageLinks": {"thumbnail": "http://books.google.com/x.jpg"}}}]}, None
        leitura._pegar_json = falso
        r = leitura.buscar_livro_online("qualquer coisa")
        self.assertEqual(r["aviso"], "")
        self.assertEqual(r["resultados"][0]["titulo"], "Livro GB")
        self.assertEqual(r["resultados"][0]["paginas"], 123)
        self.assertTrue(r["resultados"][0]["capa_url"].startswith("https://books.google.com/"))

    def test_aviso_com_detalhe_quando_tudo_falha(self):
        leitura._pegar_json = lambda url, tentativas, timeout: (None, "HTTPError: 503")
        r = leitura.buscar_livro_online("outra busca")
        self.assertEqual(r["resultados"], [])
        self.assertIn("503", r["aviso"])
        self.assertIn("Open Library", r["aviso"])
        self.assertIn("Google Books", r["aviso"])

    def test_open_library_normal_e_cache(self):
        chamadas = []

        def falso(url, tentativas, timeout):
            chamadas.append(url)
            return {"docs": [{"title": "Livro OL", "author_name": ["Fulano"], "number_of_pages_median": 99, "cover_i": 7}]}, None
        leitura._pegar_json = falso
        r1 = leitura.buscar_livro_online("Busca Repetida")
        r2 = leitura.buscar_livro_online("busca repetida")
        self.assertEqual(r1["resultados"][0]["capa_url"], "https://covers.openlibrary.org/b/id/7-M.jpg")
        self.assertEqual(r1, r2)
        self.assertEqual(len(chamadas), 1)  # a segunda veio do cache
        leitura._pegar_json = lambda *a, **k: self.fail("nao deveria ir a rede: esta no cache do banco")
        self.assertEqual(leitura.buscar_livro_online("BUSCA REPETIDA")["resultados"], r1["resultados"])

    def test_isbn_usa_endpoint_direto(self):
        urls = []

        def falso(url, tentativas, timeout):
            urls.append(url)
            return {"ISBN:9780140328721": {"title": "Fantastic Mr Fox", "authors": [{"name": "Roald Dahl"}],
                                           "number_of_pages": 96,
                                           "cover": {"medium": "https://covers.openlibrary.org/b/id/1-M.jpg"}}}, None
        leitura._pegar_json = falso
        r = leitura.buscar_livro_online("978-0-14-032872-1")
        self.assertIn("/api/books", urls[0])
        self.assertIn("ISBN%3A9780140328721", urls[0])
        self.assertEqual(r["resultados"][0]["titulo"], "Fantastic Mr Fox")
        self.assertEqual(r["resultados"][0]["paginas"], 96)

    def test_url_error_de_tempo_conta_como_demora(self):
        import socket
        import urllib.error

        def abrir(*a, **k):
            raise urllib.error.URLError(socket.timeout("timed out"))
        original = leitura.urllib.request.urlopen
        leitura.urllib.request.urlopen = abrir
        try:
            dados, erro = leitura._pegar_json("https://exemplo.invalid/", tentativas=1, timeout=1)
        finally:
            leitura.urllib.request.urlopen = original
        self.assertIsNone(dados)
        self.assertEqual(erro, "demorou demais")


class TestInicioPerfil(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = leitura.criar_servidor()
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_inicio_metas_semana_e_mes(self):
        chamar("POST", "/api/config", {"meta_diaria_min": 30, "meta_semanal_min": 0})
        _, lv = chamar("POST", "/api/livros", {"titulo": "Livro Inicio", "paginas": 100, "status": "lendo"})
        chamar("POST", "/api/sessoes", {"livro_id": lv["id"], "minutos": 40, "pagina_final": 20})
        st, r = chamar("GET", "/api/inicio")
        self.assertEqual(st, 200)
        self.assertEqual(r["meta_diaria_min"], 30)
        self.assertEqual(r["meta_semanal_min"], 210)  # sem meta semanal: 7 x meta diaria
        self.assertGreaterEqual(r["hoje_min"], 40)
        self.assertEqual(len(r["semana"]), 7)
        hoje = [d for d in r["semana"] if d["hoje"]][0]
        self.assertTrue(hoje["meta_batida"])
        self.assertGreaterEqual(r["mes"]["metas_batidas"], 1)
        self.assertTrue(any(l["id"] == lv["id"] for l in r["continue"]))
        self.assertEqual(chamar("GET", "/api/inicio?mes=2026-13")[0], 400)
        self.assertEqual(chamar("GET", "/api/inicio?mes=2026-02")[1]["mes"]["dias"][-1]["numero"], 28)

    def test_favoritos_limite_de_tres_e_perfil(self):
        ids = [chamar("POST", "/api/livros", {"titulo": f"Fav {i}"})[1]["id"] for i in range(4)]
        for i in ids[:3]:
            self.assertEqual(chamar("PUT", f"/api/livros/{i}", {"favorito": True})[0], 200)
        st, r = chamar("PUT", f"/api/livros/{ids[3]}", {"favorito": True})
        self.assertEqual(st, 400)
        self.assertIn("3 livros favoritos", r["erro"])
        chamar("PUT", f"/api/livros/{ids[0]}", {"favorito": False})
        self.assertEqual(chamar("PUT", f"/api/livros/{ids[3]}", {"favorito": True})[0], 200)
        _, p = chamar("GET", "/api/perfil")
        self.assertEqual(len(p["favoritos"]), 3)
        self.assertTrue(p["sessoes"] >= 0 and p["conquistas"])
        self.assertTrue(all({"id", "titulo", "obtida", "atual", "alvo"} <= set(c) for c in p["conquistas"]))
        for i in ids:
            chamar("DELETE", f"/api/livros/{i}")

    def test_nome_do_perfil_e_comparativo(self):
        _, c = chamar("POST", "/api/config", {"perfil_nome": "  Leitora Teste  "})
        self.assertEqual(c["perfil_nome"], "Leitora Teste")
        self.assertEqual(chamar("GET", "/api/perfil")[1]["nome"], "Leitora Teste")
        for periodo in ("semana", "mes", "ano"):
            r = chamar("GET", f"/api/relatorio?periodo={periodo}")[1]
            self.assertEqual(set(r["anterior"]), {"minutos", "paginas", "sessoes", "dias_com_leitura", "livros_concluidos"})
        self.assertEqual(chamar("POST", "/api/config", {"meta_diaria_min": 2000})[0], 400)

    def test_conquista_primeira_sessao_e_melhor_sequencia(self):
        self.assertEqual(leitura._melhor_sequencia({"2026-01-01", "2026-01-02", "2026-01-03", "2026-01-10"}), 3)
        self.assertEqual(leitura._melhor_sequencia(set()), 0)

    def test_capa_local_cache_e_estante3d(self):
        import http.server, urllib.request, urllib.error
        png = b"\x89PNG\r\n\x1a\n" + b"x" * 3000

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(s):
                s.send_response(200); s.send_header("Content-Type", "image/png"); s.send_header("Content-Length", str(len(png))); s.end_headers(); s.wfile.write(png)
            def log_message(s, *a): pass
        fake = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{fake.server_port}/c.png"
        _, lv = chamar("POST", "/api/livros", {"titulo": "Com Capa"})
        leitura.executar("UPDATE livros SET capa_url = ? WHERE id = ?", (url, lv["id"]))   # a API so aceita capas de hosts conhecidos; o teste grava direto
        _, sem = chamar("POST", "/api/livros", {"titulo": "Sem Capa"})
        base = f"http://127.0.0.1:{leitura.PORTA}"
        r = urllib.request.urlopen(f"{base}/capa/{lv['id']}", timeout=5)
        self.assertEqual((r.status, r.headers["Content-Type"]), (200, "image/png"))
        fake.shutdown(); fake.server_close()                 # a segunda leitura vem do cache em disco
        self.assertEqual(urllib.request.urlopen(f"{base}/capa/{lv['id']}", timeout=5).status, 200)
        for caminho in (f"/capa/{sem['id']}", "/capa/999999"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + caminho, timeout=5)
            self.assertEqual(e.exception.code, 404)
        js = urllib.request.urlopen(f"{base}/static/three/three.module.min.js", timeout=10)
        self.assertIn("javascript", js.headers["Content-Type"])
        chamar("DELETE", f"/api/livros/{lv['id']}"); chamar("DELETE", f"/api/livros/{sem['id']}")


class TestChaveGoogle(unittest.TestCase):
    CHAVE = "AIzaSyTESTE_chave-falsa_1234567890abcd"

    @classmethod
    def setUpClass(cls):
        cls.srv = leitura.criar_servidor()
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.original = leitura._pegar_json
        leitura.executar("DELETE FROM cache_busca")
        chamar("POST", "/api/config", {"google_books_key": ""})

    def tearDown(self):
        leitura._pegar_json = self.original
        chamar("POST", "/api/config", {"google_books_key": ""})

    def test_config_nunca_devolve_a_chave(self):
        _, c = chamar("POST", "/api/config", {"google_books_key": self.CHAVE})
        self.assertTrue(c["google_key_definida"])
        self.assertEqual(c["google_key_final"], self.CHAVE[-4:])
        self.assertNotIn(self.CHAVE, json.dumps(chamar("GET", "/api/config")[1]))
        _, c = chamar("POST", "/api/config", {"google_books_key": ""})
        self.assertFalse(c["google_key_definida"])

    def test_chave_invalida_e_recusada(self):
        self.assertEqual(chamar("POST", "/api/config", {"google_books_key": "curta"})[0], 400)
        self.assertEqual(chamar("POST", "/api/config", {"google_books_key": "x" * 30 + " &key=1"})[0], 400)

    def test_com_chave_google_vai_primeiro(self):
        chamar("POST", "/api/config", {"google_books_key": self.CHAVE})
        urls = []

        def falso(url, tentativas, timeout):
            urls.append(url)
            return {"items": [{"volumeInfo": {"title": "Via Google", "authors": ["A"], "pageCount": 10}}]}, None
        leitura._pegar_json = falso
        r = leitura.buscar_livro_online("teste chave")
        self.assertEqual(r["resultados"][0]["titulo"], "Via Google")
        self.assertEqual(len(urls), 1)
        self.assertIn("googleapis.com", urls[0])
        self.assertIn("key=" + self.CHAVE, urls[0])

    def test_com_chave_cai_para_open_library(self):
        chamar("POST", "/api/config", {"google_books_key": self.CHAVE})

        def falso(url, tentativas, timeout):
            if "googleapis" in url:
                return None, "HTTPError: 403"
            return {"docs": [{"title": "Via OL", "author_name": ["B"]}]}, None
        leitura._pegar_json = falso
        self.assertEqual(leitura.buscar_livro_online("reserva")["resultados"][0]["titulo"], "Via OL")

    def test_sem_chave_open_library_primeiro(self):
        urls = []

        def falso(url, tentativas, timeout):
            urls.append(url)
            return {"docs": [{"title": "Via OL", "author_name": ["B"]}]}, None
        leitura._pegar_json = falso
        leitura.buscar_livro_online("sem chave")
        self.assertIn("openlibrary", urls[0])
        self.assertEqual(len(urls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
