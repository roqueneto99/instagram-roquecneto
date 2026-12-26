"""Testes com eventos simulados: nada chama a Meta nem a IA de verdade."""

import hashlib
import hmac
import json
import os
import tempfile

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ.update(VERIFY_TOKEN="vt", APP_SECRET="seg", PAINEL_SENHA="s", IG_ACCESS_TOKEN="x", IG_USER_ID="999")

import pytest
from fastapi.testclient import TestClient

import app as A
import db
import ia
import meta

ENVIADOS = []


@pytest.fixture(autouse=True)
def falsos(monkeypatch):
    ENVIADOS.clear()

    def req(metodo, caminho, **kw):
        ENVIADOS.append((metodo, caminho, kw))
        if caminho.endswith("/messages"):
            return {"recipient_id": "1", "message_id": f"m{len(ENVIADOS)}"}
        if caminho.endswith("/replies"):
            return {"id": "r1"}
        return {"username": "joao.silva", "name": "João Silva"}

    monkeypatch.setattr(meta, "_req", req)
    # resposta da IA a comentário fica desligada nos testes, a não ser nos que ligam com _liga_ia
    reais = ia.regras()
    monkeypatch.setattr(ia, "regras", lambda: {**reais, "responder_comentarios_ligado": False, "directs_ia_ligado": True})
    monkeypatch.setattr(A, "avisar", lambda *a, **k: None)
    yield


def sugestao(cat, resp="Oi João! Segue o link.", humano=False):
    return lambda hist, nome=None, cliente=None: {"categoria": cat, "resposta": resp, "motivo": "teste", "pede_humano": humano}


def assinar(corpo):
    return "sha256=" + hmac.new(b"seg", corpo, hashlib.sha256).hexdigest()


def dm(cli, mid, texto, sender="111"):
    corpo = json.dumps({"object": "instagram", "entry": [{"id": "999", "time": 1, "messaging": [
        {"sender": {"id": sender}, "recipient": {"id": "999"}, "timestamp": 1, "message": {"mid": mid, "text": texto}}]}]}).encode()
    return cli.post("/webhook", content=corpo, headers={"x-hub-signature-256": assinar(corpo)})


def comentario(cli, cid, texto, de="222"):
    corpo = json.dumps({"object": "instagram", "entry": [{"id": "999", "time": 1, "changes": [{"field": "comments", "value": {
        "id": cid, "from": {"id": de, "username": "maria"}, "text": texto, "media": {"id": "555"}}}]}]}).encode()
    return cli.post("/webhook", content=corpo, headers={"x-hub-signature-256": assinar(corpo)})


@pytest.fixture
def cli():
    with TestClient(A.app) as c:
        db.put("modo", "rascunho")
        yield c


AUTH = ("roque", "s")


def test_verificacao(cli):
    assert cli.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"}).text == "42"
    assert cli.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "errado", "hub.challenge": "42"}).status_code == 403


def test_assinatura_invalida(cli):
    r = cli.post("/webhook", content=b"{}", headers={"x-hub-signature-256": "sha256=000"})
    assert r.status_code == 401


def test_dm_vira_rascunho_no_modo_rascunho(cli, monkeypatch):
    monkeypatch.setattr(ia, "sugerir", sugestao("mba"))
    assert dm(cli, "a1", "quanto custa o MBA?").status_code == 200
    fila = db.pendentes()
    assert len(fila) == 1 and fila[0]["categoria"] == "mba"
    assert not [e for e in ENVIADOS if e[1].endswith("/messages")]
    # webhook repetido não duplica
    dm(cli, "a1", "quanto custa o MBA?")
    assert len(db.pendentes()) == 1


def test_aprovar_no_painel_envia(cli, monkeypatch):
    monkeypatch.setattr(ia, "sugerir", sugestao("duvida_ia"))
    dm(cli, "b1", "qual IA você usa?", sender="333")
    rid = [r for r in db.pendentes() if r["igsid"] == "333"][0]["id"]
    assert "qual IA você usa?" in cli.get("/painel", auth=AUTH).text
    r = cli.post(f"/painel/rascunho/{rid}/enviar", data={"texto": "Uso o Claude no dia a dia."}, auth=AUTH, follow_redirects=False)
    assert r.status_code == 303
    assert db.rascunho(rid)["status"] == "enviado"
    env = [e for e in ENVIADOS if e[1].endswith("/messages")][-1]
    assert env[2]["json"]["recipient"]["id"] == "333" and "Claude" in env[2]["json"]["message"]["text"]


def test_automatico_so_categoria_simples(cli, monkeypatch):
    db.put("modo", "automatico")
    monkeypatch.setattr(ia, "sugerir", sugestao("mba", "Oi! O link é este."))
    dm(cli, "c1", "me passa o link do MBA", sender="444")
    assert [e for e in ENVIADOS if e[1].endswith("/messages") and e[2]["json"]["recipient"]["id"] == "444"]
    monkeypatch.setattr(ia, "sugerir", sugestao("duvida_ia"))
    ENVIADOS.clear()
    dm(cli, "c2", "e qual ferramenta pra planilha?", sender="444")
    assert not [e for e in ENVIADOS if e[1].endswith("/messages")]
    assert [r for r in db.pendentes() if r["igsid"] == "444"]


def test_comercial_vai_para_humano(cli, monkeypatch):
    db.put("modo", "automatico")
    monkeypatch.setattr(ia, "sugerir", sugestao("comercial", "Vou ver com ele."))
    dm(cli, "d1", "quero te contratar para uma palestra", sender="555")
    assert db.contato("555")["humano"] == 1
    textos = [e[2]["json"]["message"]["text"] for e in ENVIADOS if e[1].endswith("/messages")]
    assert textos == [ia.regras()["aviso_humano"]]  # só o aviso, nunca a sugestão
    # próxima mensagem não passa pela IA
    monkeypatch.setattr(ia, "sugerir", lambda *a, **k: (_ for _ in ()).throw(AssertionError("não devia chamar a IA")))
    dm(cli, "d2", "pode ser semana que vem?", sender="555")


def test_eco_do_app_tira_rascunho(cli, monkeypatch):
    monkeypatch.setattr(ia, "sugerir", sugestao("outro"))
    dm(cli, "e1", "oi Roque", sender="666")
    assert [r for r in db.pendentes() if r["igsid"] == "666"]
    corpo = json.dumps({"object": "instagram", "entry": [{"id": "999", "messaging": [
        {"sender": {"id": "999"}, "recipient": {"id": "666"}, "message": {"mid": "e2", "text": "oi!", "is_echo": True}}]}]}).encode()
    cli.post("/webhook", content=corpo, headers={"x-hub-signature-256": assinar(corpo)})
    assert not [r for r in db.pendentes() if r["igsid"] == "666"]


def test_comentou_recebeu_desligado(cli, monkeypatch):
    r = ia.regras()
    monkeypatch.setattr(ia, "regras", lambda: {**r, "comentou_recebeu_ligado": False})
    comentario(cli, "k0", "Quero saber do mba!")
    assert not ENVIADOS


def test_comentou_recebeu(cli, monkeypatch):
    r = ia.regras()
    monkeypatch.setattr(ia, "regras", lambda: {**r, "comentou_recebeu_ligado": True})
    comentario(cli, "k1", "Quero saber do mba!")
    privados = [e for e in ENVIADOS if e[1].endswith("/messages")]
    assert privados[0][2]["json"]["recipient"] == {"comment_id": "k1"}
    assert "bsspce.com.br" in privados[0][2]["json"]["message"]["text"]
    assert [e for e in ENVIADOS if e[1] == "k1/replies"]
    ENVIADOS.clear()
    comentario(cli, "k2", "MBA")  # mesma pessoa, mesma palavra: não manda de novo
    comentario(cli, "k3", "que legal o post")  # sem palavra: nada
    assert not ENVIADOS
    assert "maria" in cli.get("/painel/comentarios", auth=AUTH).text


def _liga_ia(monkeypatch, av):
    r = ia.regras()
    monkeypatch.setattr(ia, "regras", lambda: {**r, "comentou_recebeu_ligado": False, "responder_comentarios_ligado": True, "directs_ia_ligado": True,
                                               "comentarios_limite_dia": 2})
    monkeypatch.setattr(ia, "avaliar_comentario", lambda texto, legenda="", cliente=None, posts=None: av)


def test_duvida_em_comentario_desligado(cli, monkeypatch):
    monkeypatch.setattr(ia, "avaliar_comentario", lambda *a, **k: pytest.fail("não devia chamar a IA"))
    comentario(cli, "d0", "Qual a diferença entre o Claude e o ChatGPT?")
    assert not ENVIADOS


def test_duvida_simples_responde_em_publico(cli, monkeypatch):
    _liga_ia(monkeypatch, {"acao": "responder", "resposta": "Os dois fazem o básico bem.", "motivo": "simples"})
    comentario(cli, "d1", "Qual a diferença entre o Claude e o ChatGPT?")
    resp = [e for e in ENVIADOS if e[1] == "d1/replies"]
    assert resp and resp[0][2]["params"]["message"].startswith("Os dois fazem o básico bem.")
    assert "IA do Roque" in resp[0][2]["params"]["message"]  # sempre assinado
    assert not [e for e in ENVIADOS if e[1].endswith("/messages")]  # nada de direct
    comentario(cli, "d1", "Qual a diferença entre o Claude e o ChatGPT?")  # webhook repetido
    assert len([e for e in ENVIADOS if e[1].endswith("/replies")]) == 1
    assert "Os dois fazem" in cli.get("/painel/comentarios", auth=AUTH).text


def test_assunto_do_roque_avisa_e_da_retorno_curto(cli, monkeypatch):
    avisos = []
    _liga_ia(monkeypatch, {"acao": "avisar", "resposta": "O Roque vai ver e te responde.", "motivo": "comercial"})
    monkeypatch.setattr(A, "avisar", lambda *a, **k: avisos.append(a))
    comentario(cli, "d2", "Você faz consultoria para empresa?")
    resp = [e for e in ENVIADOS if e[1] == "d2/replies"]
    assert avisos and resp and "IA do Roque" in resp[0][2]["params"]["message"]


def test_ofensa_so_avisa(cli, monkeypatch):
    avisos = []
    _liga_ia(monkeypatch, {"acao": "avisar", "resposta": "", "motivo": "provocação"})
    monkeypatch.setattr(A, "avisar", lambda *a, **k: avisos.append(a))
    comentario(cli, "d9", "isso é tudo mentira, seu picareta", de="901")
    assert avisos and not [e for e in ENVIADOS if e[1].endswith("/replies")]


def test_elogio_e_resposta_de_resposta_ficam_sem_resposta(cli, monkeypatch):
    _liga_ia(monkeypatch, {"acao": "ignorar", "resposta": "", "motivo": "elogio"})
    comentario(cli, "d3", "Muito bom o conteúdo, parabéns!")
    assert not [e for e in ENVIADOS if e[1].endswith("/replies")]
    _liga_ia(monkeypatch, {"acao": "responder", "resposta": "Sim.", "motivo": "x"})
    corpo = json.dumps({"object": "instagram", "entry": [{"id": "999", "time": 1, "changes": [{"field": "comments", "value": {
        "id": "d4", "parent_id": "d1", "from": {"id": "333", "username": "ze"}, "text": "mas e o Gemini, serve também?",
        "media": {"id": "555"}}}]}]}).encode()
    cli.post("/webhook", content=corpo, headers={"x-hub-signature-256": assinar(corpo)})
    assert not [e for e in ENVIADOS if e[1].endswith("/replies")]


def test_limite_diario_de_respostas(cli, monkeypatch):
    _liga_ia(monkeypatch, {"acao": "responder", "resposta": "Resposta curta.", "motivo": "simples"})
    with db.conexao() as c:
        c.execute("delete from comentarios where palavra='IA'")
    for i in range(4):
        comentario(cli, f"l{i}", "Como eu começo a usar IA no trabalho?", de=str(400 + i))
    assert len([e for e in ENVIADOS if e[1].endswith("/replies")]) == 2


def test_base_entra_no_pedido_da_karen():
    sis = ia._sistema_comentario(ia.regras())
    assert "Prompt pronto não resolve" in sis and "—" not in ia.base()


def test_direct_sem_ia(cli, monkeypatch):
    r = ia.regras()
    monkeypatch.setattr(ia, "regras", lambda: {**r, "directs_ia_ligado": False})
    monkeypatch.setattr(ia, "sugerir", lambda *a, **k: pytest.fail("a IA não pode ler direct"))
    dm(cli, "priv1", "oi Roque, tudo bem?", sender="8801")
    assert not [e for e in ENVIADOS if e[1].endswith("/messages")]
    assert not [x for x in db.pendentes() if x["igsid"] == "8801"]


def test_lista_de_posts_para_citar(monkeypatch):
    meta._POSTS.update(quando=0, lista=[])
    monkeypatch.setattr(meta, "_req", lambda m, c, **k: {"data": [
        {"id": "1", "caption": "Pare de usar prompt pronto.\n\nresto", "media_type": "VIDEO"},
        {"id": "2", "caption": "#so #hashtag", "media_type": "IMAGE"},
        {"id": "3", "media_type": "CAROUSEL_ALBUM"},
        {"id": "4", "caption": "Como nasce um agente de IA?", "media_type": "CAROUSEL_ALBUM"}]})
    lista = meta.posts_publicados()
    assert [p["id"] for p in lista] == ["1", "4"] and lista[0]["tipo"] == "vídeo"
    txt = ia._lista_posts(lista)
    assert '- vídeo: "Pare de usar prompt pronto."' in txt and '- post: "Como nasce um agente de IA?"' in txt
    meta._POSTS.update(quando=0, lista=[])


def test_resposta_com_link_ou_vazia_nao_sai_sozinha():
    class Falso:
        def __init__(self, txt):
            self.messages = self
            self._t = txt

        def create(self, **k):
            return type("M", (), {"content": [type("B", (), {"type": "text", "text": self._t})()]})()

    assert ia.avaliar_comentario("x?", cliente=Falso('{"acao":"responder","resposta":"veja https://x.com"}'))["acao"] == "avisar"
    assert ia.avaliar_comentario("x?", cliente=Falso('{"acao":"responder","resposta":""}'))["acao"] == "avisar"
    assert ia.avaliar_comentario("x?", cliente=Falso("sem json"))["acao"] == "avisar"
    quebrado = '{"acao": "responder", "resposta": "Tem um vídeo aqui no perfil sobre isso: "Pare de usar prompt pronto".", "motivo": "simples"}'
    rq = ia.avaliar_comentario("x?", cliente=Falso(quebrado))
    assert rq["acao"] == "responder" and "Pare de usar prompt pronto" in rq["resposta"]
    cortado = '{"acao": "responder", "resposta": "Uma pasta por projeto e um arquivo de índice."'
    assert ia.avaliar_comentario("x?", cliente=Falso(cortado))["acao"] == "responder"
    assert "não deu para ler" in ia.avaliar_comentario("x?", cliente=Falso("sem json"))["motivo"]
    ok = ia.avaliar_comentario("x?", cliente=Falso('{"acao":"responder","resposta":"Sim — funciona."}'))
    assert ok["acao"] == "responder" and "—" not in ok["resposta"]


def test_janela_24h(cli, monkeypatch):
    monkeypatch.setattr(ia, "sugerir", sugestao("outro"))
    dm(cli, "f1", "oi", sender="777")
    with db.conexao() as c:
        c.execute("update contatos set ultima_entrada=? where igsid='777'", (db.agora() - 30 * 3600,))
    with pytest.raises(meta.ErroMeta):
        meta.enviar_dm("777", "x", humano=False)
    meta.enviar_dm("777", "x", humano=True)
    assert ENVIADOS[-1][2]["json"]["tag"] == "HUMAN_AGENT"


def test_painel_pede_senha(cli):
    assert cli.get("/painel").status_code == 401
    assert cli.get("/painel", auth=("roque", "errada")).status_code == 401


def test_ia_le_json_e_tira_travessao():
    class Bloco:
        type = "text"
        text = 'Claro: {"categoria":"mba","resposta":"Oi — segue o link","motivo":"pediu link","pede_humano":false}'

    class Cli:
        class messages:
            @staticmethod
            def create(**kw):
                assert "MBA" in kw["system"] and "Nunca" in kw["system"]
                return type("R", (), {"content": [Bloco()]})

    s = ia.sugerir([{"direcao": "entrada", "texto": "link do mba?"}], cliente=Cli())
    assert s["categoria"] == "mba" and "—" not in s["resposta"]


def test_proximo_quarto():
    from datetime import datetime, timezone
    f = A.segundos_ate_proximo_quarto
    assert f(datetime(2026, 12, 26, 11, 59, 0, tzinfo=timezone.utc)) == 80
    assert f(datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)) == 920
    assert f(datetime(2026, 12, 26, 12, 14, 50, tzinfo=timezone.utc)) == 30


def test_publicador_sem_token_nao_chama(monkeypatch):
    import asyncio
    monkeypatch.delenv("GH_DISPATCH_TOKEN", raising=False)
    assert asyncio.run(A.disparar_publicador()) is None
