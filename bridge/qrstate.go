package main

import (
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"time"

	qrcode "github.com/skip2/go-qrcode"
)

// QRState keeps the latest pairing code so /qr can answer without touching disk.
type QRState struct {
	mu      sync.RWMutex
	code    string
	updated time.Time
	paired  bool
}

type QRSnapshot struct {
	Code      string
	UpdatedAt time.Time
	Paired    bool
}

func (q *QRState) Set(code string) {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.code = code
	q.updated = time.Now()
}

func (q *QRState) MarkPaired() {
	q.mu.Lock()
	defer q.mu.Unlock()
	q.paired = true
	q.code = ""
}

func (q *QRState) Snapshot() QRSnapshot {
	q.mu.RLock()
	defer q.mu.RUnlock()
	return QRSnapshot{Code: q.code, UpdatedAt: q.updated, Paired: q.paired}
}

// ASCII renders for terminal display; small-string halves the height.
func (q *QRState) ASCII() string {
	snap := q.Snapshot()
	if snap.Code == "" {
		return ""
	}
	code, err := qrcode.New(snap.Code, qrcode.Medium)
	if err != nil {
		return ""
	}
	return code.ToSmallString(true)
}

func writeQRFiles(dir, code string) error {
	png, err := qrcode.Encode(code, qrcode.Medium, 512)
	if err != nil {
		return fmt.Errorf("encode qr png: %w", err)
	}
	if err := writeFileAtomic(filepath.Join(dir, "qr.txt"), []byte(code+"\n"), 0o600); err != nil {
		return err
	}
	if err := writeFileAtomic(filepath.Join(dir, "qr.png"), png, 0o600); err != nil {
		return err
	}
	return nil
}

// writeFileAtomic keeps /qr readers from seeing a half-written code after a
// reconnect or a disk hiccup.
func writeFileAtomic(path string, data []byte, perm os.FileMode) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), ".tmp-*")
	if err != nil {
		return fmt.Errorf("create temp for %s: %w", path, err)
	}
	name := tmp.Name()
	defer func() { _ = os.Remove(name) }()
	if err := tmp.Chmod(perm); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("chmod temp for %s: %w", path, err)
	}
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("write temp for %s: %w", path, err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("close temp for %s: %w", path, err)
	}
	if err := os.Rename(name, path); err != nil {
		return fmt.Errorf("rename temp to %s: %w", path, err)
	}
	return nil
}
