package main

import (
	"database/sql"
	"fmt"
	"sync"
	"time"
)

const sentIDRetention = 24 * time.Hour

// SentIDs is the echo-loop guard: every outbound message ID is recorded here
// before the message leaves, so WhatsApp's echo of that message is ignorable.
type SentIDs struct {
	mu  sync.RWMutex
	ids map[string]time.Time
	db  *sql.DB
}

func NewSentIDs(db *sql.DB) (*SentIDs, error) {
	s := &SentIDs{ids: make(map[string]time.Time), db: db}
	if db == nil {
		return s, nil
	}
	if _, err := db.Exec(`CREATE TABLE IF NOT EXISTS sent_ids (
		id TEXT PRIMARY KEY,
		at INTEGER NOT NULL
	)`); err != nil {
		return nil, fmt.Errorf("create sent_ids: %w", err)
	}
	cutoff := time.Now().Add(-sentIDRetention).Unix()
	rows, err := db.Query(`SELECT id, at FROM sent_ids WHERE at >= ?`, cutoff)
	if err != nil {
		return nil, fmt.Errorf("load sent_ids: %w", err)
	}
	defer rows.Close()
	for rows.Next() {
		var id string
		var at int64
		if err := rows.Scan(&id, &at); err != nil {
			return nil, fmt.Errorf("scan sent_ids: %w", err)
		}
		s.ids[id] = time.Unix(at, 0)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("iterate sent_ids: %w", err)
	}
	return s, nil
}

func (s *SentIDs) Add(id string) error {
	now := time.Now()
	s.mu.Lock()
	s.ids[id] = now
	s.mu.Unlock()
	if s.db == nil {
		return nil
	}
	_, err := s.db.Exec(
		`INSERT INTO sent_ids (id, at) VALUES (?, ?)
		 ON CONFLICT (id) DO UPDATE SET at = excluded.at`, id, now.Unix())
	if err != nil {
		return fmt.Errorf("record sent id: %w", err)
	}
	return nil
}

func (s *SentIDs) Has(id string) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	_, ok := s.ids[id]
	return ok
}

func (s *SentIDs) Prune(before time.Time) error {
	s.mu.Lock()
	for id, at := range s.ids {
		if at.Before(before) {
			delete(s.ids, id)
		}
	}
	s.mu.Unlock()
	if s.db == nil {
		return nil
	}
	if _, err := s.db.Exec(`DELETE FROM sent_ids WHERE at < ?`, before.Unix()); err != nil {
		return fmt.Errorf("prune sent ids: %w", err)
	}
	return nil
}

func (s *SentIDs) Close() error {
	if s == nil || s.db == nil {
		return nil
	}
	return s.db.Close()
}
