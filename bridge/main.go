package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	_ "modernc.org/sqlite"
)

const (
	defaultDataDir    = "./data"
	defaultListenAddr = "127.0.0.1:8831"
	defaultBrain      = "http://127.0.0.1:8832"
)

func main() {
	dataDir := envOr("WA_BRIDGE_DATA_DIR", defaultDataDir)
	listenAddr := envOr("WA_BRIDGE_LISTEN", defaultListenAddr)
	if err := os.MkdirAll(dataDir, 0o700); err != nil {
		log.Fatalf("create data dir: %v", err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	logger := waLog.Stdout("wa-agent-bridge", "INFO", true)
	container, cli, err := openWhatsApp(ctx, dataDir, logger)
	if err != nil {
		log.Fatalf("open whatsapp store: %v", err)
	}
	defer container.Close()

	app, err := buildApp(dataDir, cli)
	if err != nil {
		log.Fatalf("build app: %v", err)
	}
	defer func() { _ = app.Sent.Close() }()
	cli.AddEventHandler(func(raw any) {
		if evt, ok := raw.(*events.Message); ok {
			go app.handleEvent(evt)
		}
	})
	// Connected can arrive after a reconnect when the store gained the LID.
	cli.AddEventHandler(func(raw any) {
		if _, ok := raw.(*events.Connected); ok {
			setOwnIDs(cli, app)
		}
	})

	go supervise(ctx, cli, app, app.QR, dataDir)
	go pruneLoop(ctx, app.Sent)

	srv := &http.Server{
		Addr:              listenAddr,
		Handler:           app.Handler(),
		ReadHeaderTimeout: 5 * time.Second,
	}
	go func() {
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Printf("http server: %v", err)
		}
	}()
	log.Printf("bridge listening on %s", listenAddr)

	<-ctx.Done()
	shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_ = srv.Shutdown(shutdownCtx)
	cli.Disconnect()
}

func buildApp(dataDir string, cli *whatsmeow.Client) (*App, error) {
	db, err := openSentDB(filepath.Join(dataDir, "wa_session.db"))
	if err != nil {
		return nil, err
	}
	sent, err := NewSentIDs(db)
	if err != nil {
		_ = db.Close()
		return nil, err
	}
	return &App{
		Start:       time.Now(),
		DataDir:     dataDir,
		Sent:        sent,
		Brain:       NewBrainClient(envOr("WA_BRAIN_URL", defaultBrain)),
		Sender:      &wameowSender{cli: cli, sent: sent},
		QR:          &QRState{},
		Download:    cli.Download,
		IsConnected: cli.IsConnected,
		IsPaired:    func() bool { return cli.Store.ID != nil },
	}, nil
}

func openWhatsApp(ctx context.Context, dataDir string, logger waLog.Logger) (*sqlstore.Container, *whatsmeow.Client, error) {
	container, err := sqlstore.New(ctx, "sqlite", sqliteDSN(filepath.Join(dataDir, "wa_session.db")), logger)
	if err != nil {
		return nil, nil, fmt.Errorf("sqlstore: %w", err)
	}
	device, err := container.GetFirstDevice(ctx)
	if err != nil {
		_ = container.Close()
		return nil, nil, fmt.Errorf("first device: %w", err)
	}
	return container, whatsmeow.NewClient(device, logger), nil
}

func openSentDB(path string) (*sql.DB, error) {
	db, err := sql.Open("sqlite", sqliteDSN(path))
	if err != nil {
		return nil, fmt.Errorf("open sent ids db: %w", err)
	}
	// A single writer avoids SQLITE_BUSY against the session store.
	db.SetMaxOpenConns(1)
	return db, nil
}

func sqliteDSN(path string) string {
	return "file:" + path +
		"?_pragma=foreign_keys(1)&_pragma=busy_timeout(5000)&_pragma=journal_mode(WAL)"
}

func supervise(ctx context.Context, cli *whatsmeow.Client, app *App, qr *QRState, dataDir string) {
	if cli.Store.ID != nil {
		setOwnIDs(cli, app)
		qr.MarkPaired()
	}
	for {
		var qrCancel context.CancelFunc
		if cli.Store.ID == nil {
			qrCtx, cancel := context.WithCancel(ctx)
			qrCancel = cancel
			if ch, err := cli.GetQRChannel(qrCtx); err != nil {
				log.Printf("qr channel: %v", err)
			} else {
				go consumeQR(qrCtx, ch, cli, app, qr, dataDir)
			}
		}
		if err := cli.Connect(); err != nil {
			log.Printf("connect failed: %v", err)
		} else {
			log.Printf("whatsapp connected")
			for cli.IsConnected() {
				select {
				case <-ctx.Done():
					if qrCancel != nil {
						qrCancel()
					}
					cli.Disconnect()
					return
				case <-time.After(5 * time.Second):
				}
			}
			log.Printf("whatsapp disconnected, reconnecting")
		}
		if qrCancel != nil {
			qrCancel()
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(3 * time.Second):
		}
	}
}

func consumeQR(ctx context.Context, ch <-chan whatsmeow.QRChannelItem, cli *whatsmeow.Client, app *App, qr *QRState, dataDir string) {
	for {
		select {
		case <-ctx.Done():
			return
		case item, ok := <-ch:
			if !ok {
				return
			}
			switch item.Event {
			case "code":
				qr.Set(item.Code)
				if err := writeQRFiles(dataDir, item.Code); err != nil {
					log.Printf("write qr files: %v", err)
				}
			case "success":
				qr.MarkPaired()
				setOwnIDs(cli, app)
				if err := os.Remove(filepath.Join(dataDir, "qr.txt")); err != nil && !errors.Is(err, os.ErrNotExist) {
					log.Printf("remove stale qr.txt: %v", err)
				}
				log.Printf("whatsapp paired")
			default:
				log.Printf("qr event %s: %v", item.Event, item.Error)
			}
		}
	}
}

func setOwnIDs(cli *whatsmeow.Client, app *App) {
	if cli.Store.ID != nil {
		app.SetOwnJID(cli.Store.ID.ToNonAD())
	}
	if !cli.Store.LID.IsEmpty() {
		app.SetOwnLID(cli.Store.LID.ToNonAD())
	}
}

func pruneLoop(ctx context.Context, sent *SentIDs) {
	ticker := time.NewTicker(time.Hour)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if err := sent.Prune(time.Now().Add(-sentIDRetention)); err != nil {
				log.Printf("prune sent ids: %v", err)
			}
		}
	}
}

func envOr(key, fallback string) string {
	if value := os.Getenv(key); value != "" {
		return value
	}
	return fallback
}
