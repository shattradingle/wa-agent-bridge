package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"time"
)

const brainTimeout = 180 * time.Second

type inboundPayload struct {
	ID        string `json:"id"`
	Text      string `json:"text,omitempty"`
	Quoted    string `json:"quoted,omitempty"`
	AudioPath string `json:"audio_path,omitempty"`
	Timestamp int64  `json:"timestamp"`
}

type brainReply struct {
	OK    bool   `json:"ok"`
	Reply string `json:"reply"`
}

// BrainClient forwards one self-chat message to the Python reply brain.
type BrainClient struct {
	URL    string
	Client *http.Client
}

func NewBrainClient(url string) *BrainClient {
	return &BrainClient{
		URL:    url,
		Client: &http.Client{Timeout: brainTimeout},
	}
}

func (b *BrainClient) Forward(ctx context.Context, id, text string, ts time.Time) (string, error) {
	return b.ForwardRich(ctx, id, text, "", "", ts)
}

// ForwardRich carries the reply quote and a downloaded voice-note path so the
// brain can resolve short replies and transcribe audio.
func (b *BrainClient) ForwardRich(ctx context.Context, id, text, quoted, audioPath string, ts time.Time) (string, error) {
	body, err := json.Marshal(inboundPayload{
		ID:        id,
		Text:      text,
		Quoted:    quoted,
		AudioPath: audioPath,
		Timestamp: ts.Unix(),
	})
	if err != nil {
		return "", fmt.Errorf("encode inbound payload: %w", err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, b.URL+"/inbound", bytes.NewReader(body))
	if err != nil {
		return "", fmt.Errorf("build inbound request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := b.Client.Do(req)
	if err != nil {
		return "", fmt.Errorf("post inbound: %w", err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return "", fmt.Errorf("read inbound reply: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("brain returned %d: %s", resp.StatusCode, raw)
	}
	var parsed brainReply
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return "", fmt.Errorf("decode inbound reply: %w", err)
	}
	return parsed.Reply, nil
}
