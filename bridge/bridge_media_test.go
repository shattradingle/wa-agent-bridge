package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func quotedEvent(chat types.JID, id, text, quoted string) *events.Message {
	evt := newEvent(chat, id, text, time.Now())
	evt.Message = &waE2E.Message{
		ExtendedTextMessage: &waE2E.ExtendedTextMessage{
			Text: proto.String(text),
			ContextInfo: &waE2E.ContextInfo{
				QuotedMessage: &waE2E.Message{Conversation: proto.String(quoted)},
			},
		},
	}
	return evt
}

func TestQuotedContextForwarded(t *testing.T) {
	var got inboundPayload
	brain := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := json.NewDecoder(r.Body).Decode(&got); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "reply": "got it"})
	}))
	defer brain.Close()

	sender := &fakeSender{}
	app := newTestApp(t, brain.URL, sender, true)
	app.handleEvent(quotedEvent(self, "quote-1", "yea", "want me to ship the build tonight?"))

	if got.Quoted != "want me to ship the build tonight?" {
		t.Fatalf("quoted context missing: %+v", got)
	}
	if got.Text != "yea" {
		t.Fatalf("original text mangled: %+v", got)
	}
	if shown := sender.sent(); len(shown) != 1 || shown[0] != "got it" {
		t.Fatalf("reply after quote not sent: %v", shown)
	}
}

func TestQuotedContextTruncated(t *testing.T) {
	long := strings.Repeat("x", 400)
	if got := quotedText(quotedEvent(self, "q", "hi", long)); len(got) != 300 {
		t.Fatalf("quote should cap at 300 chars, got %d", len(got))
	}
}

func TestVoiceNoteDownloadedAndForwarded(t *testing.T) {
	var got inboundPayload
	found := false
	brain := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := json.NewDecoder(r.Body).Decode(&got); err != nil {
			http.Error(w, "bad json", http.StatusBadRequest)
			return
		}
		if got.AudioPath != "" {
			data, err := os.ReadFile(got.AudioPath)
			found = err == nil && string(data) == "fake-ogg-bytes"
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "reply": "heard you"})
	}))
	defer brain.Close()

	sender := &fakeSender{}
	app := newTestApp(t, brain.URL, sender, true)
	app.Download = func(context.Context, whatsmeow.DownloadableMessage) ([]byte, error) {
		return []byte("fake-ogg-bytes"), nil
	}
	evt := newEvent(self, "voice-1", "", time.Now())
	evt.Message = &waE2E.Message{AudioMessage: &waE2E.AudioMessage{}}
	app.handleEvent(evt)

	if got.AudioPath == "" || !found {
		t.Fatalf("audio was not downloaded to a readable temp path: %+v", got)
	}
	if _, err := os.Stat(got.AudioPath); !os.IsNotExist(err) {
		t.Fatalf("temp audio should be removed after the round trip: %v", err)
	}
	if shown := sender.sent(); len(shown) != 1 || shown[0] != "heard you" {
		t.Fatalf("voice reply not sent: %v", shown)
	}
}

func TestVoiceNoteDownloadFailureDropsQuietly(t *testing.T) {
	calls := 0
	brain := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "reply": "nope"})
	}))
	defer brain.Close()

	sender := &fakeSender{}
	app := newTestApp(t, brain.URL, sender, true)
	app.Download = func(context.Context, whatsmeow.DownloadableMessage) ([]byte, error) {
		return nil, context.DeadlineExceeded
	}
	evt := newEvent(self, "voice-2", "", time.Now())
	evt.Message = &waE2E.Message{AudioMessage: &waE2E.AudioMessage{}}
	app.handleEvent(evt)

	if calls != 0 || len(sender.sent()) != 0 {
		t.Fatalf("failed download must not reach brain: calls=%d sent=%v", calls, sender.sent())
	}
}
