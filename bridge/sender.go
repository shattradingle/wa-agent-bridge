package main

import (
	"context"
	"fmt"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

// TextSender is the one write path to WhatsApp. HTTP /send and brain replies
// both go through it, which guarantees every message ID is echo-guarded.
type TextSender interface {
	SendText(ctx context.Context, to types.JID, text string) (string, error)
}

type wameowSender struct {
	cli  *whatsmeow.Client
	sent *SentIDs
}

func (s *wameowSender) SendText(ctx context.Context, to types.JID, text string) (string, error) {
	id := string(s.cli.GenerateMessageID())
	// Record BEFORE sending: the echo can arrive while the send is in flight.
	if err := s.sent.Add(id); err != nil {
		return "", fmt.Errorf("guard outbound id: %w", err)
	}
	_, err := s.cli.SendMessage(ctx, to, &waE2E.Message{
		Conversation: proto.String(text),
	}, whatsmeow.SendRequestExtra{ID: types.MessageID(id)})
	if err != nil {
		return "", fmt.Errorf("send whatsapp message: %w", err)
	}
	return id, nil
}
