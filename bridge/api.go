package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"path/filepath"
	"strings"
	"time"
)

const maxBody = 64 << 10

func (a *App) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", a.health)
	mux.HandleFunc("GET /qr", a.qr)
	mux.HandleFunc("POST /send", a.send)
	return mux
}

func (a *App) health(w http.ResponseWriter, _ *http.Request) {
	connected, paired := a.ready()
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":        true,
		"connected": connected,
		"paired":    paired,
		"jid":       a.OwnJID().String(),
		"lid":       a.OwnLID().String(),
		"uptime_s":  int(time.Since(a.Start).Seconds()),
	})
}

func (a *App) qr(w http.ResponseWriter, _ *http.Request) {
	snap := a.QR.Snapshot()
	var updated int64
	if !snap.UpdatedAt.IsZero() {
		updated = snap.UpdatedAt.Unix()
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"paired":     snap.Paired,
		"qr":         snap.Code,
		"qr_png":     filepath.Join(a.DataDir, "qr.png"),
		"updated_at": updated,
		"ascii":      a.QR.ASCII(),
	})
}

type sendRequest struct {
	Text string `json:"text"`
}

type sendResponse struct {
	OK    bool   `json:"ok"`
	ID    string `json:"id,omitempty"`
	Error string `json:"error,omitempty"`
}

func (a *App) send(w http.ResponseWriter, r *http.Request) {
	connected, paired := a.ready()
	target := a.targetJID()
	if !connected || !paired || target.IsEmpty() {
		writeJSON(w, http.StatusServiceUnavailable, sendResponse{
			OK: false, Error: "whatsapp not connected or paired",
		})
		return
	}
	var req sendRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBody)).Decode(&req); err != nil {
		var maxErr *http.MaxBytesError
		if errors.As(err, &maxErr) {
			writeJSON(w, http.StatusRequestEntityTooLarge, sendResponse{OK: false, Error: "body too large"})
			return
		}
		writeJSON(w, http.StatusBadRequest, sendResponse{OK: false, Error: "invalid json"})
		return
	}
	if strings.TrimSpace(req.Text) == "" {
		writeJSON(w, http.StatusBadRequest, sendResponse{OK: false, Error: "text required"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 90*time.Second)
	defer cancel()
	id, err := a.Sender.SendText(ctx, target, req.Text)
	if err != nil {
		log.Printf("http send failed: %v", err)
		writeJSON(w, http.StatusBadGateway, sendResponse{OK: false, Error: err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, sendResponse{OK: true, ID: id})
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(payload); err != nil {
		log.Printf("write response: %v", err)
	}
}
