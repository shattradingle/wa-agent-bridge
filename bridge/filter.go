package main

import (
	"strings"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

const historySlack = 30 * time.Second

// shouldHandle is the single accept predicate for self-chat messages. It is
// deliberately pure so the tests can exercise every rejection reason directly.
func shouldHandle(evt *events.Message, ownJID, ownLID types.JID, start time.Time, sent *SentIDs) bool {
	return rejectReason(evt, ownJID, ownLID, start, sent) == ""
}

// rejectReason returns the first rule that drops a message, or "" if it is a
// genuine self-chat input. The reason is also used for concise diagnostics.
func rejectReason(evt *events.Message, ownJID, ownLID types.JID, start time.Time, sent *SentIDs) string {
	if evt == nil || evt.Message == nil {
		return "empty event"
	}
	if ownJID.IsEmpty() && ownLID.IsEmpty() {
		return "own identity unknown"
	}
	// Friends, groups, broadcasts and status updates must never reach the brain.
	chat := evt.Info.Chat.ToNonAD()
	matchesOwn := (!ownJID.IsEmpty() && chat == ownJID) || (!ownLID.IsEmpty() && chat == ownLID)
	if chat.IsEmpty() || !matchesOwn {
		return "foreign chat"
	}
	if evt.Info.IsGroup {
		return "group"
	}
	// Our own send echoes are not user input.
	if sent != nil && sent.Has(string(evt.Info.ID)) {
		return "echo"
	}
	// History sync replays are old; the slack covers phone clock skew.
	if evt.Info.Timestamp.Before(start.Add(-historySlack)) {
		return "old history"
	}
	if evt.Message.GetProtocolMessage() != nil || evt.Message.GetReactionMessage() != nil {
		return "protocol or reaction"
	}
	if strings.TrimSpace(messageText(evt)) == "" && evt.Message.GetAudioMessage() == nil {
		return "empty text"
	}
	return ""
}

// messageText reads only plain text bodies; captions/media are out of scope.
func messageText(evt *events.Message) string {
	if evt == nil || evt.Message == nil {
		return ""
	}
	return bodyText(evt.Message)
}

func bodyText(msg *waE2E.Message) string {
	if msg == nil {
		return ""
	}
	if text := msg.GetConversation(); text != "" {
		return text
	}
	if ext := msg.GetExtendedTextMessage(); ext != nil {
		return ext.GetText()
	}
	return ""
}

// quotedText returns the text the user swiped to reply to, capped so one long
// quote cannot crowd out the actual new message in the brain prompt.
func quotedText(evt *events.Message) string {
	if evt == nil || evt.Message == nil {
		return ""
	}
	ext := evt.Message.GetExtendedTextMessage()
	if ext == nil {
		return ""
	}
	quoted := strings.TrimSpace(bodyText(ext.GetContextInfo().GetQuotedMessage()))
	if runes := []rune(quoted); len(runes) > 300 {
		quoted = string(runes[:300])
	}
	return strings.TrimSpace(quoted)
}
