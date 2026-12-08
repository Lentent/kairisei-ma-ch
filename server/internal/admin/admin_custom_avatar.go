package admin

import (
	"context"
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

//go:embed avatarworker/*.py avatarworker/motion-specs.tsv
var avatarWorker embed.FS

//go:embed web/admin_custom_avatar.js
var customAvatarJS []byte

//go:embed web/admin_avatar_preview.js
var avatarPreviewJS []byte

const avatarUploadLimit = 96 << 20
const avatarJobTimeout = 4 * time.Minute

var avatarDraftID = regexp.MustCompile(`^draft-[0-9]+$`)

type avatarStudio struct {
	mu sync.Mutex
}

type avatarDraftIndex struct {
	Active   string `json:"active"`
	Previous string `json:"previous,omitempty"`
}

func avatarPython() (string, error) {
	if path := os.Getenv("KAIRI_AVATAR_PYTHON"); path != "" {
		return exec.LookPath(path)
	}
	for _, name := range []string{"python3", "python"} {
		if path, err := exec.LookPath(name); err == nil {
			return path, nil
		}
	}
	return "", errors.New("找不到 Python，请设置 KAIRI_AVATAR_PYTHON 指向已安装 UnityPy、ufbx 和 Pillow 的 Python")
}

func avatarWork(ctx context.Context, root, draft, action, motion string) error {
	python, err := avatarPython()
	if err != nil {
		return err
	}
	worker, err := os.MkdirTemp("", "kairi-avatar-worker-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(worker)
	entries, err := avatarWorker.ReadDir("avatarworker")
	if err != nil {
		return err
	}
	for _, entry := range entries {
		raw, err := avatarWorker.ReadFile("avatarworker/" + entry.Name())
		if err != nil {
			return err
		}
		if err = os.WriteFile(filepath.Join(worker, entry.Name()), raw, 0600); err != nil {
			return err
		}
	}
	ctx, cancel := context.WithTimeout(ctx, avatarJobTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, python, filepath.Join(worker, "studio.py"), action, root, draft, "--motion", motion)
	cmd.Dir = worker
	cmd.Env = append(os.Environ(), "PYTHONIOENCODING=utf-8", "PYTHONUTF8=1")
	out, err := cmd.CombinedOutput()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if err != nil {
		message := strings.TrimSpace(string(out))
		if len(message) > 3500 {
			message = message[len(message)-3500:]
		}
		return fmt.Errorf("3D 资源处理失败：%w\n%s", err, message)
	}
	return nil
}

func avatarWrite(path string, data []byte) error {
	temp, err := os.CreateTemp(filepath.Dir(path), ".avatar-write-")
	if err != nil {
		return err
	}
	defer os.Remove(temp.Name())
	_, writeErr := temp.Write(data)
	if err = errors.Join(writeErr, temp.Close()); err != nil {
		return err
	}
	return os.Rename(temp.Name(), path)
}

func avatarIndex(directory string) (avatarDraftIndex, error) {
	var state avatarDraftIndex
	raw, err := os.ReadFile(filepath.Join(directory, "index.json"))
	if errors.Is(err, os.ErrNotExist) {
		return state, nil
	}
	if err != nil {
		return state, err
	}
	if err = json.Unmarshal(raw, &state); err != nil {
		return state, err
	}
	if !avatarDraftID.MatchString(state.Active) || (state.Previous != "" && !avatarDraftID.MatchString(state.Previous)) {
		return state, errors.New("变身草稿索引无效")
	}
	return state, nil
}

func sendAvatarDraft(w http.ResponseWriter, directory string, state avatarDraftIndex) {
	if state.Active == "" {
		WriteAdminJSON(w, 200, map[string]any{"template": "avt_120"})
		return
	}
	draft := filepath.Join(directory, state.Active)
	info, err := os.ReadFile(filepath.Join(draft, "analysis.json"))
	if err != nil {
		WriteAdminError(w, 500, err.Error())
		return
	}
	settings, err := os.ReadFile(filepath.Join(draft, "options.json"))
	if err != nil {
		WriteAdminError(w, 500, err.Error())
		return
	}
	WriteAdminJSON(w, 200, map[string]any{
		"template": "avt_120", "id": state.Active, "revision": resourceHash(settings),
		"has_previous": state.Previous != "", "analysis": json.RawMessage(info), "options": json.RawMessage(settings),
	})
}

func (a *API) customAvatar(w http.ResponseWriter, r *http.Request) {
	root, err := a.collectionRoot()
	if err != nil {
		WriteAdminError(w, 409, "当前服务未配置完整的变身资源集")
		return
	}
	root, err = filepath.Abs(root)
	if err != nil {
		WriteAdminError(w, 500, err.Error())
		return
	}
	action := strings.TrimPrefix(r.URL.Path, "/api/custom-avatar/")
	if r.Method != http.MethodGet {
		check := r
		if action == "import" {
			if r.Header.Get("Content-Type") != "application/zip" {
				WriteAdminError(w, 415, "请选择素材 ZIP")
				return
			}
			check = r.Clone(r.Context())
			check.Header.Set("Content-Type", "application/json")
		}
		if err = requireAdminMutation(check); err != nil {
			WriteAdminError(w, 403, err.Error())
			return
		}
		controller := http.NewResponseController(w)
		_ = controller.SetReadDeadline(time.Now().Add(2 * time.Minute))
		_ = controller.SetWriteDeadline(time.Now().Add(avatarJobTimeout + 2*time.Minute))
	}
	a.avatarStudio.mu.Lock()
	defer a.avatarStudio.mu.Unlock()
	directory := filepath.Join(filepath.Dir(root), "_local", "data", "custom-avatar")
	state, err := avatarIndex(directory)
	if err != nil {
		WriteAdminError(w, 500, err.Error())
		return
	}
	if r.Method == http.MethodGet {
		sendAvatarDraft(w, directory, state)
		return
	}
	if action == "import" {
		state, err = importAvatar(w, r, directory, root, state)
		if err != nil {
			WriteAdminError(w, 400, err.Error())
			return
		}
		sendAvatarDraft(w, directory, state)
		return
	}
	if state.Active == "" || r.Header.Get("X-Avatar-Draft") != state.Active {
		WriteAdminError(w, 409, "当前草稿已更换，请刷新后台页面")
		return
	}
	draft := filepath.Join(directory, state.Active)
	settings, err := os.ReadFile(filepath.Join(draft, "options.json"))
	if err != nil {
		WriteAdminError(w, 500, err.Error())
		return
	}
	if r.Header.Get("X-Avatar-Revision") != resourceHash(settings) {
		WriteAdminError(w, 409, "草稿已被更新，请刷新后台页面")
		return
	}
	switch action {
	case "restore":
		if state.Previous == "" {
			WriteAdminError(w, 409, "没有上一份素材草稿")
			return
		}
		state.Active, state.Previous = state.Previous, state.Active
		raw, _ := json.Marshal(state)
		if err = avatarWrite(filepath.Join(directory, "index.json"), raw); err == nil {
			sendAvatarDraft(w, directory, state)
		}
	case "save":
		var next json.RawMessage
		if err = DecodeAdminJSONLimit(r, &next, 12<<20); err == nil {
			stage := filepath.Join(draft, "options.next.json")
			defer os.Remove(stage)
			if err = avatarWrite(stage, next); err == nil {
				err = avatarWork(r.Context(), root, draft, "validate", "")
			}
			if err == nil {
				err = os.Rename(stage, filepath.Join(draft, "options.json"))
			}
			if err == nil {
				WriteAdminJSON(w, 200, map[string]string{"revision": resourceHash(next)})
			}
		}
	case "preview", "export":
		var request struct {
			Motion string `json:"motion"`
		}
		if err = decodeAdminJSON(r, &request); err == nil {
			err = avatarOutput(w, r, root, draft, action, request.Motion)
		}
	default:
		http.NotFound(w, r)
	}
	if err != nil {
		WriteAdminError(w, 400, err.Error())
	}
}

func importAvatar(w http.ResponseWriter, r *http.Request, directory, root string, previous avatarDraftIndex) (avatarDraftIndex, error) {
	if err := os.MkdirAll(directory, 0700); err != nil {
		return previous, err
	}
	draft, err := os.MkdirTemp(directory, "draft-")
	if err != nil {
		return previous, err
	}
	keep := false
	defer func() {
		if !keep {
			_ = os.RemoveAll(draft)
		}
	}()
	upload := filepath.Join(draft, "upload.zip")
	file, err := os.Create(upload)
	if err != nil {
		return previous, err
	}
	body := http.MaxBytesReader(w, r.Body, avatarUploadLimit)
	_, err = io.Copy(file, body)
	if err = errors.Join(err, file.Close()); err != nil {
		return previous, err
	}
	if err = avatarWork(r.Context(), root, draft, "import", ""); err != nil {
		return previous, err
	}
	_ = os.Remove(upload)
	state := avatarDraftIndex{Active: filepath.Base(draft), Previous: previous.Active}
	raw, _ := json.Marshal(state)
	if err = avatarWrite(filepath.Join(directory, "index.json"), raw); err != nil {
		return previous, err
	}
	keep = true
	if old := previous.Previous; old != "" && old != previous.Active {
		_ = os.RemoveAll(filepath.Join(directory, old))
	}
	return state, nil
}

func avatarOutput(w http.ResponseWriter, r *http.Request, root, draft, action, motion string) error {
	preview := filepath.Join(draft, "preview.json")
	export := filepath.Join(draft, "export")
	if action == "export" {
		if err := os.RemoveAll(export); err != nil {
			return err
		}
		defer os.RemoveAll(export)
	} else {
		defer os.Remove(preview)
	}
	if err := avatarWork(r.Context(), root, draft, action, motion); err != nil {
		return err
	}
	if action == "preview" {
		file, err := os.Open(preview)
		if err != nil {
			return err
		}
		defer file.Close()
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		_, _ = io.Copy(w, file)
		return nil
	}
	result, err := packAvatarResources(root, export)
	if err != nil {
		return err
	}
	w.Header().Set("Content-Type", "application/zip")
	w.Header().Set("Content-Disposition", `attachment; filename="avt_120-resource-update.zip"`)
	_, _ = w.Write(result)
	return nil
}

func packAvatarResources(root, export string) (result []byte, err error) {
	defer func() {
		if recovered := recover(); recovered != nil {
			result, err = nil, fmt.Errorf("变身资源索引布局不支持：%v", recovered)
		}
	}()
	files, original := map[string][]byte{}, map[string][]byte{}
	read := func(path string) ([]byte, error) {
		raw, err := os.ReadFile(filepath.Join(root, filepath.FromSlash(path)))
		if err == nil {
			original[path] = raw
		}
		return raw, err
	}
	var assetMap, manifest map[string]any
	for name, target := range map[string]*map[string]any{"asset-map.json": &assetMap, "resource-set.json": &manifest} {
		raw, err := read(name)
		if err != nil {
			return nil, err
		}
		if err = json.Unmarshal(raw, target); err != nil {
			return nil, err
		}
	}
	const adminManifest = "_local/control/server/cn602-admin-assets/manifest.json"
	if files[adminManifest], err = read(adminManifest); err != nil {
		return nil, err
	}
	replaced := map[string]bool{}
	for _, bundle := range []string{"main_c/chr/chr_avt_120_mdl.dat", "main_n/chr/chr_avt_120_anm.dat", "main_c/chr/chr_avt_120_img.dat"} {
		name := "resources/patch/" + bundle
		if _, err = read(name); err != nil {
			return nil, err
		}
		files[name], err = os.ReadFile(filepath.Join(export, filepath.FromSlash(bundle)))
		if err != nil {
			return nil, err
		}
		replaced[bundle] = true
	}
	for _, raw := range assetMap["bundles"].([]any) {
		bundle := raw.(map[string]any)
		if name := bundle["bundle"].(string); replaced[name] {
			bundle["scrambled"] = false
			delete(replaced, name)
		}
	}
	if len(replaced) != 0 {
		return nil, errors.New("资源索引缺少变身模型、动作或图片登记")
	}
	var report map[string]any
	raw, err := os.ReadFile(filepath.Join(export, "report.json"))
	if err != nil {
		return nil, err
	}
	if err = json.Unmarshal(raw, &report); err != nil {
		return nil, err
	}
	report["template"] = "avt_120"
	return finishCustomResourcePatch(files, original, assetMap, manifest, read, report,
		"艾丝 120 变身资源更新。应用前核对 configuration.json 中的 base_sha256 并备份对应文件。"+
			"将 resource-set 按原路径合并后重启服务，使用 CDN 时同步变更资源。恢复备份可回退本次更换。")
}
