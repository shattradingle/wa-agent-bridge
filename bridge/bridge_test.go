package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

var self = types.NewJID("123", "s.whatsapp.net").ToNonAD()

func newEvent(chat types.JID, id, text string, ts time.Time) *events.Message {
	return &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{Chat: chat, Sender: chat},
			ID:            types.MessageID(id),
			Timestamp:     ts,
		},
		Message: &waE2E.Message{Conversation: proto.String(text)},
	}
}

type fakeSender struct {
	mu    sync.Mutex
	texts []string
	id    string
	err   error
}

func (f *fakeSender) SendText(_ context.Context, _ types.JID, text string) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.err != nil {
		return "", f.err
	}
	f.texts = append(f.texts, text)
	if f.id == "" {
		return "fake-id", nil
	}
	return f.id, nil
}

func (f *fakeSender) sent() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.texts...)
}

func TestSentIDsEchoGuard(t *testing.T) {
	sent, err := NewSentIDs(nil)
	if err != nil {
		t.Fatal(err)
	}
	if sent.Has("m1") {
		t.Fatal("unknown id should not be guarded")
	}
	if err := sent.Add("m1"); err != nil {
		t.Fatal(err)
	}
	if !sent.Has("m1") {
		t.Fatal("recorded id should be guarded")
	}
	if err := sent.Prune(time.Now().Add(time.Hour)); err != nil {
		t.Fatal(err)
	}
	if sent.Has("m1") {
		t.Fatal("prune should drop future-stamped ids")
	}
}

func TestSentIDsPersistAndPrune(t *testing.T) {
	db, err := openSentDB(t.TempDir() + "/sent.db")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	sent, err := NewSentIDs(db)
	if err != nil {
		t.Fatal(err)
	}
	if err := sent.Add("persisted"); err != nil {
		t.Fatal(err)
	}
	reloaded, err := NewSentIDs(db)
	if err != nil {
		t.Fatal(err)
	}
	if !reloaded.Has("persisted") {
		t.Fatal("guard ids must survive a process restart")
	}
	if err := reloaded.Prune(time.Now().Add(time.Hour)); err != nil {
		t.Fatal(err)
	}
	after, err := NewSentIDs(db)
	if err != nil {
		t.Fatal(err)
	}
	if after.Has("persisted") {
		t.Fatal("sqlite prune must remove the row")
	}
}

func TestShouldHandle(t *testing.T) {
	start := time.Now()
	sent, _ := NewSentIDs(nil)
	now := start
	noLID := types.EmptyJID

	if !shouldHandle(newEvent(self, "ok", "hi", now), self, noLID, start, sent) {
		t.Fatal("own self-chat text should pass")
	}
	other := types.NewJID("456", "s.whatsapp.net").ToNonAD()
	if shouldHandle(newEvent(other, "other", "hi", now), self, noLID, start, sent) {
		t.Fatal("messages from friends must be ignored")
	}
	group := types.NewJID("123-456", "g.us")
	if shouldHandle(newEvent(group, "group", "hi", now), self, noLID, start, sent) {
		t.Fatal("group messages must be ignored")
	}
	status := types.NewJID("status", "broadcast")
	if shouldHandle(newEvent(status, "status", "hi", now), self, noLID, start, sent) {
		t.Fatal("status updates must be ignored")
	}
	old := newEvent(self, "old", "hi", start.Add(-time.Minute))
	if shouldHandle(old, self, noLID, start, sent) {
		t.Fatal("history replays must be ignored")
	}
	if shouldHandle(newEvent(self, "empty", "   ", now), self, noLID, start, sent) {
		t.Fatal("empty text must be ignored")
	}
	protocol := newEvent(self, "proto", "hi", now)
	protocol.Message = &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{}}
	if shouldHandle(protocol, self, noLID, start, sent) {
		t.Fatal("protocol messages must be ignored")
	}
	reaction := newEvent(self, "reaction", "hi", now)
	reaction.Message = &waE2E.Message{ReactionMessage: &waE2E.ReactionMessage{}}
	if shouldHandle(reaction, self, noLID, start, sent) {
		t.Fatal("reactions must be ignored")
	}

	_ = sent.Add("echo")
	if shouldHandle(newEvent(self, "echo", "our own echo", now), self, noLID, start, sent) {
		t.Fatal("our own send echo must be ignored")
	}
}

func TestShouldHandleLIDSelfChat(t *testing.T) {
	start := time.Now()
	sent, _ := NewSentIDs(nil)
	ownLID := types.NewJID("987654321", "lid").ToNonAD()
	lidChat := types.NewJID("987654321", "lid").ToNonAD()

	if !shouldHandle(newEvent(lidChat, "lid-ok", "hi", start), self, ownLID, start, sent) {
		t.Fatal("own LID self-chat should pass")
	}
	// A LID is only self when it matches; another person's LID stays foreign.
	foreignLID := types.NewJID("555", "lid").ToNonAD()
	if shouldHandle(newEvent(foreignLID, "lid-foreign", "hi", start), self, ownLID, start, sent) {
		t.Fatal("foreign LID chat must be ignored")
	}
	if shouldHandle(newEvent(lidChat, "lid-unset", "hi", start), self, types.EmptyJID, start, sent) {
		t.Fatal("LID chat must be ignored when own LID is unknown")
	}
	// Phone-JID self-chat must still pass while a LID is also known.
	if !shouldHandle(newEvent(self, "pn-ok", "hi", start), self, ownLID, start, sent) {
		t.Fatal("phone self-chat should pass alongside LID")
	}
}

func newTestApp(t *testing.T, brainURL string, sender TextSender, paired bool) *App {
	t.Helper()
	sent, err := NewSentIDs(nil)
	if err != nil {
		t.Fatal(err)
	}
	app := &App{
		Start:       time.Now(),
		DataDir:     t.TempDir(),
		Sent:        sent,
		Brain:       NewBrainClient(brainURL),
		Sender:      sender,
		QR:          &QRState{},
		IsConnected: func() bool { return paired },
		IsPaired:    func() bool { return paired },
	}
	app.SetOwnJID(self)
	return app
}

func TestHealthAndQR(t *testing.T) {
	app := newTestApp(t, "http://unused", &fakeSender{}, true)
	app.QR.Set("qr-code-value")
	srv := httptest.NewServer(app.Handler())
	defer srv.Close()

	resp, err := http.Get(srv.URL + "/health")
	if err != nil {
		t.Fatal(err)
	}
	var health map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&health); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 200 || health["ok"] != true || health["jid"] != self.String() {
		t.Fatalf("bad health: status=%d body=%v", resp.StatusCode, health)
	}

	qresp, err := http.Get(srv.URL + "/qr")
	if err != nil {
		t.Fatal(err)
	}
	var qr map[string]any
	if err := json.NewDecoder(qresp.Body).Decode(&qr); err != nil {
		t.Fatal(err)
	}
	qresp.Body.Close()
	if qr["qr"] != "qr-code-value" || qr["paired"] != false {
		t.Fatalf("bad qr body: %v", qr)
	}
	if qr["qr_png"] != app.DataDir+"/qr.png" {
		t.Fatalf("qr path should point at data dir: %v", qr["qr_png"])
	}
	if ascii, _ := qr["ascii"].(string); ascii == "" {
		t.Fatal("ascii qr should be rendered")
	}
}

func TestSendHandler(t *testing.T) {
	sender := &fakeSender{id: "wa-1"}
	app := newTestApp(t, "http://unused", sender, false)
	srv := httptest.NewServer(app.Handler())
	defer srv.Close()

	resp, err := http.Post(srv.URL+"/send", "application/json", strings.NewReader(`{"text":"hello"}`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("unpaired send must be 503, got %d", resp.StatusCode)
	}

	app.IsConnected = func() bool { return true }
	app.IsPaired = func() bool { return true }
	resp, err = http.Post(srv.URL+"/send", "application/json", strings.NewReader(`{"text":"hello"}`))
	if err != nil {
		t.Fatal(err)
	}
	var body map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 200 || body["id"] != "wa-1" || body["ok"] != true {
		t.Fatalf("bad send: status=%d body=%v", resp.StatusCode, body)
	}
	if got := sender.sent(); len(got) != 1 || got[0] != "hello" {
		t.Fatalf("sender did not receive text: %v", got)
	}

	resp, err = http.Post(srv.URL+"/send", "application/json", strings.NewReader(`{bad`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("malformed json must be 400, got %d", resp.StatusCode)
	}
}

func TestInboundToBrainToOutbound(t *testing.T) {
	var got inboundPayload
	brain := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/inbound" {
			http.NotFound(w, r)
			return
		}
		if err := json.NewDecoder(r.Body).Decode(&got); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "reply": "sounds good"})
	}))
	defer brain.Close()

	sender := &fakeSender{}
	app := newTestApp(t, brain.URL, sender, true)
	app.handleEvent(newEvent(self, "in-1", "yo whats up", time.Now()))

	if got.ID != "in-1" || got.Text != "yo whats up" {
		t.Fatalf("brain got wrong inbound payload: %+v", got)
	}
	if got := sender.sent(); len(got) != 1 || got[0] != "sounds good" {
		t.Fatalf("brain reply was not sent back: %v", got)
	}
}

func TestHandleEventSkipsEchoAndForeign(t *testing.T) {
	brainCalls := 0
	brain := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		brainCalls++
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "reply": "nope"})
	}))
	defer brain.Close()

	sender := &fakeSender{}
	app := newTestApp(t, brain.URL, sender, true)
	_ = app.Sent.Add("echo")

	app.handleEvent(newEvent(self, "echo", "our own text", time.Now()))
	other := types.NewJID("999", "s.whatsapp.net").ToNonAD()
	app.handleEvent(newEvent(other, "foreign", "hi", time.Now()))

	if brainCalls != 0 || len(sender.sent()) != 0 {
		t.Fatalf("echo/foreign events must not reach brain: calls=%d sends=%v", brainCalls, sender.sent())
	}
}

func TestSendHandlerBridgeFailure(t *testing.T) {
	app := newTestApp(t, "http://unused", &fakeSender{err: context.DeadlineExceeded}, true)
	srv := httptest.NewServer(app.Handler())
	defer srv.Close()

	resp, err := http.Post(srv.URL+"/send", "application/json", bytes.NewBufferString(`{"text":"hello"}`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadGateway {
		t.Fatalf("sender failure should be 502, got %d", resp.StatusCode)
	}
}
