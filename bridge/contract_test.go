package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

type contractFixtures struct {
	Inbound struct {
		Valid []struct {
			Name          string         `json:"name"`
			Payload       map[string]any `json:"payload"`
			Expected      inboundPayload `json:"expected"`
			BrainResponse struct {
				OK    bool   `json:"ok"`
				Reply string `json:"reply"`
			} `json:"brain_response"`
		} `json:"valid"`
		Invalid []struct {
			Name           string         `json:"name"`
			Payload        map[string]any `json:"payload"`
			ExpectedStatus int            `json:"expected_status"`
		} `json:"invalid"`
	} `json:"inbound"`
	Send struct {
		Valid []struct {
			Name           string         `json:"name"`
			Request        map[string]any `json:"request"`
			Response       sendResponse   `json:"response"`
			ExpectedStatus int            `json:"expected_status"`
		} `json:"valid"`
		Invalid []struct {
			Name           string         `json:"name"`
			Request        map[string]any `json:"request"`
			Response       sendResponse   `json:"response"`
			ExpectedStatus int            `json:"expected_status"`
		} `json:"invalid"`
		RawInvalid []struct {
			Name           string       `json:"name"`
			Raw            string       `json:"raw"`
			Response       sendResponse `json:"response"`
			ExpectedStatus int          `json:"expected_status"`
		} `json:"raw_invalid"`
	} `json:"send"`
}

func loadContractFixtures(t *testing.T) contractFixtures {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "protocol", "fixtures.json"))
	if err != nil {
		t.Fatalf("read protocol fixtures: %v", err)
	}
	var out contractFixtures
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("decode protocol fixtures: %v", err)
	}
	return out
}

func TestProtocolSchemaValidJSON(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "protocol", "schema.json"))
	if err != nil {
		t.Fatalf("read protocol schema: %v", err)
	}
	var schema map[string]any
	if err := json.Unmarshal(raw, &schema); err != nil {
		t.Fatalf("decode protocol schema: %v", err)
	}
	defs, ok := schema["$defs"].(map[string]any)
	if !ok {
		t.Fatalf("schema missing $defs")
	}
	for _, name := range []string{"inbound_request", "inbound_response", "send_request", "send_response"} {
		if _, exists := defs[name]; !exists {
			t.Fatalf("schema missing definition %q", name)
		}
	}
}

func TestContractInboundWireFormat(t *testing.T) {
	fixtures := loadContractFixtures(t)
	if len(fixtures.Inbound.Valid) == 0 {
		t.Fatal("expected valid inbound fixtures")
	}
	for _, tc := range fixtures.Inbound.Valid {
		t.Run(tc.Name, func(t *testing.T) {
			var wireBody map[string]any
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/inbound" || r.Method != http.MethodPost {
					http.NotFound(w, r)
					return
				}
				if err := json.NewDecoder(r.Body).Decode(&wireBody); err != nil {
					t.Fatalf("decode inbound wire body: %v", err)
				}
				_ = json.NewEncoder(w).Encode(tc.BrainResponse)
			}))
			defer srv.Close()

			client := NewBrainClient(srv.URL)
			ts := time.Unix(tc.Expected.Timestamp, 0).UTC()
			reply, err := client.ForwardRich(
				context.Background(),
				tc.Expected.ID,
				tc.Expected.Text,
				tc.Expected.Quoted,
				tc.Expected.AudioPath,
				ts,
			)
			if err != nil {
				t.Fatalf("ForwardRich failed: %v", err)
			}
			if reply != tc.BrainResponse.Reply {
				t.Fatalf("reply mismatch: got %q want %q", reply, tc.BrainResponse.Reply)
			}
			if !reflect.DeepEqual(wireBody, tc.Payload) {
				t.Fatalf("wire payload mismatch:\n got: %#v\nwant: %#v", wireBody, tc.Payload)
			}
		})
	}
}

func TestContractSendEndpoint(t *testing.T) {
	fixtures := loadContractFixtures(t)

	for _, tc := range fixtures.Send.Valid {
		t.Run("valid/"+tc.Name, func(t *testing.T) {
			sender := &fakeSender{id: tc.Response.ID}
			app := newTestApp(t, "http://unused", sender, true)
			srv := httptest.NewServer(app.Handler())
			defer srv.Close()

			body, err := json.Marshal(tc.Request)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := http.Post(srv.URL+"/send", "application/json", bytes.NewReader(body))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			if resp.StatusCode != tc.ExpectedStatus {
				t.Fatalf("status=%d want %d", resp.StatusCode, tc.ExpectedStatus)
			}
			var got sendResponse
			if err := json.NewDecoder(resp.Body).Decode(&got); err != nil {
				t.Fatal(err)
			}
			if got != tc.Response {
				t.Fatalf("send response=%+v want %+v", got, tc.Response)
			}
		})
	}

	for _, tc := range fixtures.Send.Invalid {
		t.Run("invalid/"+tc.Name, func(t *testing.T) {
			app := newTestApp(t, "http://unused", &fakeSender{}, true)
			srv := httptest.NewServer(app.Handler())
			defer srv.Close()

			body, err := json.Marshal(tc.Request)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := http.Post(srv.URL+"/send", "application/json", bytes.NewReader(body))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			if resp.StatusCode != tc.ExpectedStatus {
				t.Fatalf("status=%d want %d", resp.StatusCode, tc.ExpectedStatus)
			}
			var got sendResponse
			if err := json.NewDecoder(resp.Body).Decode(&got); err != nil {
				t.Fatal(err)
			}
			if got != tc.Response {
				t.Fatalf("send error response=%+v want %+v", got, tc.Response)
			}
		})
	}

	for _, tc := range fixtures.Send.RawInvalid {
		t.Run("raw_invalid/"+tc.Name, func(t *testing.T) {
			app := newTestApp(t, "http://unused", &fakeSender{}, true)
			srv := httptest.NewServer(app.Handler())
			defer srv.Close()

			resp, err := http.Post(srv.URL+"/send", "application/json", strings.NewReader(tc.Raw))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			if resp.StatusCode != tc.ExpectedStatus {
				t.Fatalf("status=%d want %d", resp.StatusCode, tc.ExpectedStatus)
			}
			var got sendResponse
			if err := json.NewDecoder(resp.Body).Decode(&got); err != nil {
				t.Fatal(err)
			}
			if got != tc.Response {
				t.Fatalf("send error response=%+v want %+v", got, tc.Response)
			}
		})
	}
}
