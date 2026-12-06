"""Registered Telegram route -> authenticated semantic front door -> email read capability."""
import json
from functools import partial
from flask import Flask
from tests.test_charlie_private_runtime import ENV, HEADERS, FakeStore, payload
from tests.test_charlie_email_planner import ENV as MODEL_ENV


def test_registered_route_reads_same_owner_brief_and_replay_sends_once(monkeypatch):
    from modules.charlie import routes, private_runtime, private_planner, email_runtime, email_store
    for name,value in {**ENV, **MODEL_ENV, "CHARLIE_EMAIL_ENABLED":"1"}.items():
        monkeypatch.setenv(name,value)
    store, sent, reads, model = FakeStore(), [], [], []
    monkeypatch.setattr(email_runtime,"oauth_config",lambda: object())
    monkeypatch.setattr(email_runtime,"configured_binding",lambda: "OWNER")
    def brief(binding):
        reads.append(binding)
        return {"success":True,"summary":"One retained Gmail obligation, source linked; coverage pending."}
    monkeypatch.setattr(email_store,"email_brief",brief)
    class Reply:
        def __enter__(self): return self
        def __exit__(self,*_): pass
        def read(self):
            return json.dumps({"choices":[{"message":{"content":json.dumps({"type":"read_email_admin","confidence":.99,"args":{},"risk_flags":[]})}}]}).encode()
    def llm(request,**_): model.append(json.loads(request.data));return Reply()
    monkeypatch.setattr(private_planner,"budgeted_urlopen",llm)
    def send(chat,text,**_): sent.append((chat,text));return {"success":True},200
    monkeypatch.setattr(routes,"handle_private_telegram_webhook",partial(private_runtime.handle_private_telegram_webhook,store=store,sender=send))
    app=Flask(__name__);app.register_blueprint(routes.charlie_bp,url_prefix="/api")
    client=app.test_client();url="/api/charlie/build-relay/telegram/webhook"
    request=payload("email-first","Give me my Gmail Admin brief")
    assert client.post(url,json=request,headers=HEADERS).status_code==200
    assert reads==["OWNER"] and len(model)==1 and len(sent)==1, (reads,model,sent,store.intents)
    assert "retained Gmail" in sent[0][1]
    assert client.post(url,json=request,headers=HEADERS).json["status"]=="duplicate_update_ignored"
    wrong=payload("email-wrong","Give me my Gmail Admin brief");wrong["message"]["from"]["id"]=99
    assert client.post(url,json=wrong,headers=HEADERS).json["status"]=="unauthorized_update_ignored"
    assert len(reads)==len(model)==len(sent)==1


def test_email_tool_rejects_missing_or_substituted_runtime_owner(monkeypatch):
    from modules.charlie import email_runtime, email_store, private_tools
    monkeypatch.setenv("CHARLIE_EMAIL_ENABLED","1")
    monkeypatch.setattr(email_runtime,"oauth_config",lambda: object())
    monkeypatch.setattr(email_runtime,"configured_binding",lambda:"OWNER")
    monkeypatch.setattr(email_store,"email_brief",lambda *_: (_ for _ in ()).throw(AssertionError("No data read")))
    for context in (None,{}, {"binding_id":"OTHER"}):
        assert private_tools.execute_private_tool("read_email_admin",{},runtime_context=context)[1]==403
