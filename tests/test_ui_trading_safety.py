"""Pure M1 trading guard contract tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run_node(source: str) -> dict:
    result = subprocess.run(
        ["node", "--input-type=commonjs", "-e", source],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_trading_guard_is_pure_account_mode_recovery_and_pending_gate() -> None:
    result = run_node(
        r'''
        const fs = require("fs");
        const vm = require("vm");
        global.window = {};
        vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/trading-safety.js", "utf8"));
        const evaluate = window.StocksToolTradingSafety.evaluateTradingSafety;
        const base = {
          accountId: "A",
          selectedAccountId: "A",
          mode: "paper",
          accountLoadGeneration: 4,
          coreDataHealthy: true,
          recoveryStatusState: "ready",
          recoveryStatus: {external_account_id: "A", mode: "paper", recovery_blocked: false},
          unresolvedTradingIntents: [],
          mobileBlocked: false,
          pendingActionKeys: new Set(),
          actionKey: "order-submit",
          businessDisabled: false,
        };
        const allowed = evaluate(base);
        const loading = evaluate({...base, recoveryStatusState: "loading"});
        const blocked = evaluate({...base, recoveryStatus: {...base.recoveryStatus, recovery_blocked: true}});
        const ownPending = evaluate({...base, pendingActionKeys: new Set(["order-submit"]), ignorePendingAction: true});
        const otherPending = evaluate({...base, pendingActionKeys: new Set(["other-action"]), actionKey: "other-action"});
        const changed = evaluate({...base, selectedAccountId: "B", expectedContext: {accountId: "A", mode: "paper", requestSignature: "old"}, requestSignature: "new"});
        const generationChanged = evaluate({...base, expectedContext: {accountId: "A", mode: "paper", requestSignature: "same", accountLoadGeneration: 4}, requestSignature: "same", accountLoadGeneration: 5});
        const businessDisabled = evaluate({...base, businessDisabled: true});
        process.stdout.write(JSON.stringify({
          allowed: !allowed.blocked,
          loading: loading.reasons,
          recoveryBlocked: blocked.reasons,
          ownPending: !ownPending.blocked,
          otherPending: otherPending.reasons,
          changed: changed.reasons,
          generationChanged: generationChanged.reasons,
          businessDisabled: businessDisabled.reasons,
        }));
        ''',
    )
    assert result["allowed"] is True
    assert "recovery_status_unavailable" in result["loading"]
    assert "recovery_blocked" in result["recoveryBlocked"]
    assert result["ownPending"] is True
    assert "pending_action" in result["otherPending"]
    assert "account_context_changed" in result["changed"]
    assert "request_signature_changed" in result["changed"]
    assert "account_context_changed" in result["generationChanged"]
    assert "business_disabled" in result["businessDisabled"]


def test_late_unknown_mutation_keeps_account_scoped_lock_and_idempotency_key() -> None:
    result = run_node(
        r'''
        (async () => {
          const fs = require("fs");
          const vm = require("vm");
          const listeners = [];
          const storage = new Map();
          global.window = {
            crypto: {randomUUID: () => "uuid-a"},
            innerWidth: 1440,
            matchMedia: () => ({matches: false, addEventListener() {}}),
            sessionStorage: {
              getItem: (key) => storage.get(key) || null,
              setItem: (key, value) => storage.set(key, value),
              removeItem: (key) => storage.delete(key),
            },
            StocksToolExecution: {setMobileReadonly() {}},
            StocksToolI18n: {TRANSLATIONS: {}},
            StocksToolFormatters: {},
          };
          global.document = {
            addEventListener: () => {},
            querySelectorAll: () => [],
            body: {},
          };
          vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/state.js", "utf8"));
          vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/trading-safety.js", "utf8"));
          vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/app.js", "utf8"));
          state.selectedAccountId = "A";
          state.accountLoadGeneration = 1;
          state.coreDataHealthy = true;
          state.recoveryStatusState = "ready";
          state.recoveryStatus = {external_account_id: "A", mode: "paper", recovery_blocked: false};
          const dialog = {
            returnValue: "confirm",
            addEventListener: (_name, callback) => listeners.push(callback),
            showModal: () => queueMicrotask(() => { dialog.returnValue = "confirm"; listeners.splice(0).forEach((callback) => callback()); }),
          };
          els.tradeConfirmDialog = dialog;
          els.tradeConfirmTitle = {textContent: ""};
          els.tradeConfirmSummary = {textContent: ""};
          els.tradeConfirmDetails = {innerHTML: ""};
          els.statusBanner = {textContent: "", className: "", classList: {remove() {}, add() {}}};
          let rejectOperation;
          let operationStarted = false;
          const mutation = runConfirmedBrokerMutation({
            actionKey: "order-submit",
            requestSignature: "A-request",
            confirmation: {title: "test", summary: "test", details: {}},
            statusElement: null,
          }, async () => {
            operationStarted = true;
            return new Promise((_resolve, reject) => { rejectOperation = reject; });
          });
          while (!operationStarted) await new Promise((resolve) => setImmediate(resolve));
          state.selectedAccountId = "B";
          state.accountLoadGeneration = 2;
          rejectOperation({code: "order_outcome_unknown", intentId: "unknown-a"});
          const outcome = await mutation;
          process.stdout.write(JSON.stringify({
            discarded: outcome.discarded === true,
            currentAccount: state.selectedAccountId,
            currentUnresolved: state.unresolvedTradingIntents,
            oldLocks: state.unknownMutationLocks?.A || [],
            pending: Array.from(state.pendingActionKeys),
            idempotencyKeys: Array.from(storage.keys()),
          }));
        })().catch((error) => { console.error(error); process.exit(1); });
        ''',
    )
    assert result["discarded"] is True
    assert result["currentAccount"] == "B"
    assert result["currentUnresolved"] == []
    assert result["oldLocks"][0]["id"] == "unknown-a"
    assert result["pending"] == []
    assert any(key.startswith("stocks-tool-idempotency:A:order-submit") for key in result["idempotencyKeys"])


def test_late_terminal_mutation_clears_original_scope_key() -> None:
    result = run_node(
        r'''
        (async () => {
          const fs = require("fs");
          const vm = require("vm");
          const listeners = [];
          const storage = new Map();
          global.window = {
            crypto: {randomUUID: () => "uuid-a"}, innerWidth: 1440,
            matchMedia: () => ({matches: false, addEventListener() {}}),
            sessionStorage: {getItem: (key) => storage.get(key) || null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key)},
            StocksToolExecution: {setMobileReadonly() {}}, StocksToolI18n: {TRANSLATIONS: {}}, StocksToolFormatters: {},
          };
          global.document = {addEventListener: () => {}, querySelectorAll: () => [], body: {}};
          vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/state.js", "utf8"));
          vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/trading-safety.js", "utf8"));
          vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/app.js", "utf8"));
          state.selectedAccountId = "A"; state.accountLoadGeneration = 1; state.coreDataHealthy = true;
          state.recoveryStatusState = "ready"; state.recoveryStatus = {external_account_id: "A", mode: "paper", recovery_blocked: false};
          const dialog = {returnValue: "confirm", addEventListener: (_name, callback) => listeners.push(callback), showModal: () => queueMicrotask(() => { dialog.returnValue = "confirm"; listeners.splice(0).forEach((callback) => callback()); })};
          els.tradeConfirmDialog = dialog; els.tradeConfirmTitle = {textContent: ""}; els.tradeConfirmSummary = {textContent: ""}; els.tradeConfirmDetails = {innerHTML: ""};
          els.statusBanner = {textContent: "", className: "", classList: {remove() {}, add() {}}};
          let rejectOperation; let started = false;
          const mutation = runConfirmedBrokerMutation({actionKey: "order-submit", requestSignature: "A-request", confirmation: {title: "test", summary: "test", details: {}}, statusElement: null}, async () => {
            started = true;
            return new Promise((_resolve, reject) => { rejectOperation = reject; });
          });
          while (!started) await new Promise((resolve) => setImmediate(resolve));
          state.selectedAccountId = "B"; state.accountLoadGeneration = 2;
          rejectOperation({status: 409, message: "terminal"});
          const outcome = await mutation;
          process.stdout.write(JSON.stringify({discarded: outcome.discarded === true, keys: Array.from(storage.keys())}));
        })().catch((error) => { console.error(error); process.exit(1); });
        ''',
    )
    assert result["discarded"] is True
    assert result["keys"] == []


def test_legacy_idempotency_record_migrates_only_with_matching_signature() -> None:
    result = run_node(
        r'''
        const fs = require("fs");
        const vm = require("vm");
        const storage = new Map();
        global.window = {
          crypto: {randomUUID: () => "new-uuid"},
          sessionStorage: {getItem: (key) => storage.get(key) || null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key)},
          innerWidth: 1440, matchMedia: () => ({matches: false, addEventListener() {}}),
          StocksToolExecution: {setMobileReadonly() {}}, StocksToolI18n: {TRANSLATIONS: {}}, StocksToolFormatters: {},
        };
        global.document = {addEventListener: () => {}, querySelectorAll: () => [], body: {}};
        vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/state.js", "utf8"));
        vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/trading-safety.js", "utf8"));
        vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/app.js", "utf8"));
        state.selectedAccountId = "A";
        const signature = JSON.stringify({account: "A", action: "submit"});
        storage.set("stocks-tool-idempotency:order-submit", JSON.stringify({key: "legacy-key", requestSignature: signature}));
        const migrated = getOrCreateIdempotencyKey("order-submit", signature, "A", "paper");
        storage.set("stocks-tool-idempotency:bad-action", "not-json");
        let malformed = false;
        try { getOrCreateIdempotencyKey("bad-action", "same", "A", "paper"); } catch (_error) { malformed = true; }
        storage.set("stocks-tool-idempotency:different", JSON.stringify({key: "legacy-different", requestSignature: JSON.stringify({account: "B"})}));
        let different = false;
        try { getOrCreateIdempotencyKey("different", signature, "A", "paper"); } catch (_error) { different = true; }
        process.stdout.write(JSON.stringify({migrated, hasScoped: storage.has("stocks-tool-idempotency:A:order-submit"), hasLegacy: storage.has("stocks-tool-idempotency:order-submit"), malformed, different, generatedDifferent: storage.has("stocks-tool-idempotency:A:different")}));
        ''',
    )
    assert result == {
        "migrated": "legacy-key",
        "hasScoped": True,
        "hasLegacy": False,
        "malformed": True,
        "different": True,
        "generatedDifferent": False,
    }


def test_write_timeout_locks_account_until_exact_key_terminal_after_reload():
    result = run_node(r"""
    (async () => {
      const fs = require("fs"), vm = require("vm"), store = new Map();
      global.window = {
        crypto:{randomUUID:()=>"12345678-0000-0001"}, innerWidth:1440,
        matchMedia:()=>({matches:false,addEventListener(){}}),
        sessionStorage:{
          get length(){return store.size}, key:i=>Array.from(store.keys())[i],
          getItem:k=>store.get(k)||null, setItem:(k,v)=>store.set(k,v), removeItem:k=>store.delete(k)
        },
        StocksToolExecution:{setMobileReadonly(){}}, StocksToolI18n:{TRANSLATIONS:{}}, StocksToolFormatters:{},
      };
      global.document = {addEventListener(){},querySelectorAll:()=>[],body:{}};
      for (const file of ["state","api-client","trading-safety","account-loader","app"])
        vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/"+file+".js","utf8"));
      document.body.dataset = {};
      showTradeConfirmation = async()=>true;
      els.statusBanner = {textContent:"",className:"",classList:{remove(){},add(){}}};
      state.selectedAccountId="A"; state.accountLoadGeneration=1; state.coreDataHealthy=true;
      state.recoveryStatusState="ready";
      state.recoveryStatus={external_account_id:"A",mode:"paper",recovery_blocked:false};
      let calls=0, during;
      global.fetch=async (url, opts)=>{
        calls++;
        during = JSON.parse([...store.values()][0]);
        return new Promise((_,reject)=>opts.signal.addEventListener("abort",()=>reject(opts.signal.reason)));
      };
      const submit=actionKey=>runConfirmedBrokerMutation({
        actionKey, requestSignature:"signature", confirmation:{}, statusElement:null,
      }, async key=>window.fetchJson("/orders/submit",{
        headers:{"Idempotency-Key":key},method:"POST",timeoutMs:5
      })).catch(()=>({}));
      await submit("order-submit");
      const held=state.unknownMutationLocks?.A?.length;
      const another=await submit("order-cancel");
      const newState={selectedAccountId:"A",accountLoadGeneration:2,accounts:[{external_account_id:"A"}]};
      let response=null, lookedUpKey=null;
      const loader=window.StocksToolAccountLoader.createAccountLoader({
        state:newState,fetchJson:async (url,opts)=>{
          if (!url.startsWith("/ops/trade-action-status?")) throw new Error("wrong route");
          lookedUpKey=opts.headers["Idempotency-Key"];
          if(!response)throw Object.assign(new Error("missing"),{status:404});
          return response;
        }
      });
      const restored=loader.rehydrateUnknownMutationLocks("A").length;
      const check=async()=> (await loader.reconcileUnknownMutationLocks("A",2)).cleared.length;
      const missing=await check();
      response={id:"action",idempotency_key:during.key,external_account_id:"A",mode:"paper",state:"unknown"};
      const unknown=await check();
      response.state="persisted"; response.idempotency_key="different";
      const wrongKey=await check();
      response.idempotency_key=during.key; response.external_account_id="B";
      const foreign=await check();
      response.external_account_id="A";
      const terminal=await check();
      process.stdout.write(JSON.stringify({held,restored,blocked:another.blocked,calls,missing,unknown,
        wrongKey,foreign,terminal,remaining:store.size,exact:lookedUpKey===during.key,
        dispatched:during.outcomePending,conflictTerminal:isTerminalMutationError({status:409,code:"idempotency_conflict"})}));
    })().catch(e=>{console.error(e);process.exit(1)});
    """)
    assert result == {
        "held": 1, "restored": 1, "blocked": True, "calls": 1, "missing": 0,
        "unknown": 0, "wrongKey": 0, "foreign": 0, "terminal": 1, "remaining": 0,
        "exact": True, "dispatched": True, "conflictTerminal": False,
    }


def test_request_timeout_covers_a_stalled_response_body():
    result = run_node(r"""
    (async () => {
      const fs = require("fs"), vm = require("vm");
      global.window = {};
      vm.runInThisContext(fs.readFileSync("src/stocks_tool/ui/static/api-client.js","utf8"));
      global.fetch = async (_url, {signal}) => ({
        ok: true,
        json: async () => new Promise((resolve, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), {once:true});
          setTimeout(() => resolve("too-late"), 80);
        }),
      });
      const outcome = await window.fetchJson("/orders/submit", {method:"POST", timeoutMs:10})
        .catch(error=>error.message);
      process.stdout.write(JSON.stringify({outcome}));
    })().catch(error=>{console.error(error);process.exit(1)});
    """)
    assert "timed out" in result["outcome"]
