package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// App ties the pure filter to the two external effects: brain forwarding and
// WhatsApp sending. Tests replace both with fakes.
type App struct {
	Start   time.Time
	DataDir string
	Sent    *SentIDs
	Brain   *BrainClient
	Sender  TextSender
	QR      *QRState
	// Download fetches and decrypts voice-note media; nil disables audio input.
	Download func(context.Context, whatsmeow.DownloadableMessage) ([]byte, error)
	// Status sources come from the live whatsmeow client; nil means not ready.
	IsConnected func() bool
	IsPaired    func() bool

	mu sync.RWMutex
	me types.JID
	// Modern WhatsApp can address "Message Yourself" with the LID server.
	lid types.JID
}

func (a *App) SetOwnJID(jid types.JID) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.me = jid.ToNonAD()
}

func (a *App) SetOwnLID(jid types.JID) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.lid = jid.ToNonAD()
}

func (a *App) OwnJID() types.JID {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return a.me
}

func (a *App) OwnLID() types.JID {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return a.lid
}

func (a *App) targetJID() types.JID {
	a.mu.RLock()
	defer a.mu.RUnlock()
	if !a.me.IsEmpty() {
		return a.me
	}
	return a.lid
}

func (a *App) ready() (connected, paired bool) {
	connected = a.IsConnected != nil && a.IsConnected()
	paired = a.IsPaired != nil && a.IsPaired()
	return connected, paired
}

func (a *App) handleEvent(evt *events.Message) {
	reason := rejectReason(evt, a.OwnJID(), a.OwnLID(), a.Start, a.Sent)
	if reason != "" {
		a.logRejectedSelfChat(evt, reason)
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), brainTimeout+30*time.Second)
	defer cancel()
	audioPath, err := a.downloadAudio(ctx, evt)
	if err != nil {
		log.Printf("voice note download failed: %v", err)
		return
	}
	if audioPath != "" {
		// The brain also deletes it; this covers a brain that never answers.
		defer func() { _ = os.Remove(audioPath) }()
	}
	reply, err := a.Brain.ForwardRich(
		ctx, string(evt.Info.ID), messageText(evt), quotedText(evt), audioPath, evt.Info.Timestamp,
	)
	if err != nil {
		log.Printf("inbound forward failed: %v", err)
		return
	}
	if reply == "" {
		return
	}
	target := a.targetJID()
	if target.IsEmpty() {
		log.Printf("reply dropped: own JID/LID unavailable")
		return
	}
	if _, err := a.Sender.SendText(ctx, target, reply); err != nil {
		log.Printf("reply send failed: %v", err)
	}
}

// downloadAudio decrypts a self-chat voice note into the shared temp dir.
func (a *App) downloadAudio(ctx context.Context, evt *events.Message) (string, error) {
	audio := evt.Message.GetAudioMessage()
	if audio == nil {
		return "", nil
	}
	if a.Download == nil {
		return "", errors.New("audio downloader not configured")
	}
	data, err := a.Download(ctx, audio)
	if err != nil {
		return "", fmt.Errorf("download audio: %w", err)
	}
	dir := filepath.Join(a.DataDir, "tmp")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", fmt.Errorf("create audio temp dir: %w", err)
	}
	file, err := os.CreateTemp(dir, "in-*.ogg")
	if err != nil {
		return "", fmt.Errorf("create audio temp file: %w", err)
	}
	name := file.Name()
	if _, err := file.Write(data); err != nil {
		_ = file.Close()
		_ = os.Remove(name)
		return "", fmt.Errorf("write audio temp file: %w", err)
	}
	if err := file.Close(); err != nil {
		_ = os.Remove(name)
		return "", fmt.Errorf("close audio temp file: %w", err)
	}
	return name, nil
}

// logRejectedSelfChat explains why an apparent self-message was dropped without
// leaking its text. Echo and history rejections are expected noise, so skip them.
func (a *App) logRejectedSelfChat(evt *events.Message, reason string) {
	if evt == nil || !evt.Info.IsFromMe || evt.Info.IsGroup {
		return
	}
	if a.Sent != nil && a.Sent.Has(string(evt.Info.ID)) {
		return
	}
	if evt.Info.Timestamp.Before(a.Start.Add(-historySlack)) {
		return
	}
	log.Printf("ignored own message chat_server=%q own_jid_set=%t own_lid_set=%t reason=%s",
		evt.Info.Chat.Server, !a.OwnJID().IsEmpty(), !a.OwnLID().IsEmpty(), reason)
}
