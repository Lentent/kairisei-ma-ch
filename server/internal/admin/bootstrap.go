package admin

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"sync"

	"github.com/go-chi/chi/v5"

	"kairisei.local/server/internal/accountstore"
	"kairisei.local/server/internal/gamestate"
	"kairisei.local/server/internal/masterdata"
	"kairisei.local/server/internal/multiplayer"
)

// AccountRuntime coordinates mutations with in-flight gameplay and drops cached
// handlers after a durable administrative update.
type AccountRuntime interface {
	AccountLock(int) *sync.Mutex
	Invalidate(int)
}

type Config struct {
	Accounts      *accountstore.Accounts
	Runtime       AccountRuntime
	Operations    *Operations
	BattleMaster  string
	CardMaster    string
	ItemMaster    string
	Multiplayer   *multiplayer.Hub
	AdvertiseHost string
	GamePort      int
	Logger        *slog.Logger
	Progression   gamestate.PlayerProgressionPolicy
	GachaBanners  map[string]string
	AssetMaps     []string
	// GachaCoverDir is the writable folder for uploaded pool covers (next to the save database).
	GachaCoverDir string
}

func New(config Config) (http.Handler, error) {
	if config.Accounts == nil || config.Runtime == nil || config.Operations == nil || config.Multiplayer == nil {
		return nil, errors.New("CN admin runtime is incomplete")
	}
	master, err := masterdata.LoadBattleRuntimeMaster(config.BattleMaster)
	if err != nil {
		return nil, err
	}
	master, err = masterdata.ExpandBattleEntries(master)
	if err != nil {
		return nil, err
	}
	groups := make([]AdminBattleGroup, 0, len(master.Groups)+4)
	knownGroups := make(map[int]struct{}, len(master.Groups)+4)
	knownBosses := make(map[int]struct{}, len(master.Replays)+4)
	replaySegments := make(map[int]int, len(master.Replays))
	for _, replay := range master.Replays {
		count := len(replay.Battles)
		if count == 0 {
			count = 1
		}
		replaySegments[replay.BossID] = count
	}
	appendGroup := func(raw json.RawMessage) error {
		var group struct {
			GroupID   int    `json:"0"`
			Name      string `json:"4"`
			PictureID int    `json:"7"`
			Bosses    []struct {
				BossID     int    `json:"0"`
				Difficulty string `json:"4"`
				IsModel    int    `json:"14"`
			} `json:"10"`
		}
		if err := json.Unmarshal(raw, &group); err != nil {
			return fmt.Errorf("decode CN admin battle group: %w", err)
		}
		if group.GroupID <= 0 || len(group.Bosses) == 0 {
			return errors.New("CN admin battle group has an invalid identity or no bosses")
		}
		if _, exists := knownGroups[group.GroupID]; exists {
			return nil
		}
		bossIDs := make([]int, len(group.Bosses))
		difficulties := make([]string, 0, len(group.Bosses))
		segmentCounts := make([]int, len(group.Bosses))
		maxSegments := 1
		category := "2d"
		for index, boss := range group.Bosses {
			if boss.BossID <= 0 {
				return errors.New("CN admin battle group has an invalid boss ID")
			}
			bossIDs[index] = boss.BossID
			if boss.Difficulty != "" && !slices.Contains(difficulties, boss.Difficulty) {
				difficulties = append(difficulties, boss.Difficulty)
			}
			segmentCounts[index] = max(1, replaySegments[boss.BossID])
			maxSegments = max(maxSegments, segmentCounts[index])
			if _, material := masterdata.BattleMaterialGroupIcons[boss.BossID/100]; material {
				category = "material"
			} else if boss.IsModel == 1 && category != "material" {
				category = "3d"
			}
			knownBosses[boss.BossID] = struct{}{}
		}
		groups = append(groups, AdminBattleGroup{
			GroupID: group.GroupID, Name: group.Name, PictureID: group.PictureID,
			BossCount: len(bossIDs), BossIDs: bossIDs, Category: category,
			Difficulties: difficulties, SegmentCounts: segmentCounts, MaxSegments: maxSegments,
			ImageURL: fmt.Sprintf("/assets/boss/%d.webp", group.PictureID),
		})
		knownGroups[group.GroupID] = struct{}{}
		return nil
	}
	for _, raw := range master.Groups {
		if err := appendGroup(raw); err != nil {
			return nil, err
		}
	}
	primaryState, err := config.Accounts.LoadState(accountstore.PrimaryUserID)
	if err != nil {
		return nil, fmt.Errorf("load CN admin baseline battle groups: %w", err)
	}
	cardMaster, err := masterdata.LoadCardRuntimeMaster(config.CardMaster)
	if err != nil {
		return nil, err
	}
	itemMaster, err := masterdata.LoadItemRuntimeMaster(config.ItemMaster)
	if err != nil {
		return nil, err
	}
	itemNames := make(map[int]string, len(itemMaster.Items))
	for _, item := range itemMaster.Items {
		itemNames[item.ItemID] = item.Name
	}
	presetsByGroup := make(map[int]*AdminGachaPreset)
	for _, gacha := range primaryState.Gachas {
		if gacha.GachaID == 90000100 || gacha.GachaID == 90000200 || config.Operations.legacyCustomGachas[gacha.GachaID] {
			continue
		}
		bannerPath, exists := config.GachaBanners[gacha.BannerKey]
		if !exists || bannerPath == "" {
			return nil, fmt.Errorf("CN managed gacha %d has no published banner", gacha.GachaID)
		}
		preset := presetsByGroup[gacha.GroupID]
		if preset == nil {
			payment := itemNames[gacha.PayTypeID]
			switch gacha.PayType {
			case 2:
				payment = "友情点"
			case 3:
				payment = "水晶"
			case 6:
				payment = "付费水晶"
			}
			preset = &AdminGachaPreset{
				PublicationKey: gacha.PublicationKey, GroupID: gacha.GroupID,
				Name: gacha.Name, BannerKey: gacha.BannerKey,
				ImageURL:      "/gacha-assets/" + gacha.BannerKey + ".png",
				PaymentItemID: gacha.PayTypeID, PaymentItem: payment,
				Price: gacha.Price, DrawCount: gacha.CardNum,
				CardCount: len(gacha.CardIDs) + len(gacha.RewardPool),
			}
			presetsByGroup[gacha.GroupID] = preset
		} else if preset.PublicationKey != gacha.PublicationKey {
			return nil, fmt.Errorf("CN managed gacha group %d has inconsistent metadata", gacha.GroupID)
		}
		preset.GachaIDs = append(preset.GachaIDs, gacha.GachaID)
	}
	gachaPresets := make([]AdminGachaPreset, 0, len(presetsByGroup))
	for _, preset := range presetsByGroup {
		sort.Ints(preset.GachaIDs)
		gachaPresets = append(gachaPresets, *preset)
	}
	sort.Slice(gachaPresets, func(left, right int) bool {
		return gachaPresets[left].GroupID < gachaPresets[right].GroupID
	})
	catalog, _, err := BuildAdminCatalog(cardMaster, itemMaster)
	if err != nil {
		return nil, err
	}
	combatCardPath := filepath.Join(filepath.Dir(config.CardMaster), "cn602-card-master", "card.csv")
	if _, statErr := os.Stat(combatCardPath); statErr == nil {
		info, err := multiplayer.LoadOperationsCardCatalog(combatCardPath, filepath.Join(filepath.Dir(config.BattleMaster), "cn602-battle-master"))
		if err != nil {
			return nil, fmt.Errorf("load admin card details: %w", err)
		}
		for i := range catalog {
			if catalog[i].Kind == "card" {
				if detail, ok := info[catalog[i].RewardTypeID]; ok {
					catalog[i].Combat = &detail
				}
			}
		}
	} else if !os.IsNotExist(statErr) {
		return nil, statErr
	}
	assetsRoot, err := filepath.Abs(filepath.Join(filepath.Dir(config.CardMaster), "cn602-admin-assets"))
	if err != nil {
		return nil, fmt.Errorf("resolve CN admin asset root: %w", err)
	}
	var cardResources map[int]adminCardResource
	if len(config.AssetMaps) > 0 {
		cardResources, err = loadAdminCardResources(cardMaster, config.CardMaster, config.AssetMaps[0])
		if err != nil {
			return nil, err
		}
	}
	catalog, err = applyAdminCatalogAssetCoverage(catalog, assetsRoot, cardResources)
	if err != nil {
		return nil, fmt.Errorf("validate CN admin catalog image coverage: %w", err)
	}
	if config.Operations.content != nil {
		for _, definition := range config.Operations.content.base.CollectionRewards {
			kind := map[int]string{14: "costume", 16: "stamp", 18: "honor"}[definition.Type]
			imageURL := ""
			if kind == "costume" || kind == "stamp" && (definition.ID < customStampFirstID || definition.ID > customStampLastID || definition.PictID > 0) {
				imageURL, err = adminOptionalImageURL(assetsRoot, fmt.Sprintf("/assets/%s/%d.webp", kind, definition.ID))
				if err == nil && imageURL == "" && kind == "stamp" {
					imageURL, err = adminOptionalImageURL(assetsRoot, fmt.Sprintf("/assets/stamp/%d.png", definition.ID))
				}
				if err != nil {
					return nil, fmt.Errorf("validate CN admin %s %d image: %w", kind, definition.ID, err)
				}
			}
			catalog = append(catalog, AdminCatalogEntry{Kind: kind, RewardType: definition.Type, RewardTypeID: definition.ID,
				Name: definition.Name, Detail: definition.Detail, PictID: definition.PictID, ImageURL: imageURL})
		}
	}
	catalogByKey := make(map[string]AdminCatalogEntry, len(catalog))
	for _, entry := range catalog {
		catalogByKey[adminCatalogKey(entry.RewardType, entry.RewardTypeID)] = entry
	}
	for index := range groups {
		imageURL, err := adminOptionalImageURL(assetsRoot, groups[index].ImageURL)
		if err != nil {
			return nil, fmt.Errorf("validate CN admin boss group %d image: %w", groups[index].GroupID, err)
		}
		groups[index].ImageURL = imageURL
	}
	pastGroups, err := buildAdminPastGroups(master.PastBossGroups, groups, catalogByKey)
	if err != nil {
		return nil, err
	}
	if content := config.Operations.content; content != nil {
		for _, list := range [][]AdminBattleGroup{groups, pastGroups} {
			for i := range list {
				for _, id := range list[i].BossIDs {
					if content.rewardBossID(id) != id {
						continue
					}
					if boss, ok := content.bosses[id]; ok {
						list[i].Bosses = append(list[i].Bosses, boss)
					}
				}
			}
		}
	}
	assetURLs := make(map[string]struct{}, len(catalog)+len(groups))
	for _, entry := range catalog {
		if entry.ImageURL != "" {
			assetURLs[entry.ImageURL] = struct{}{}
		}
	}
	for _, group := range groups {
		if group.ImageURL != "" {
			assetURLs[group.ImageURL] = struct{}{}
		}
	}
	for _, group := range config.Operations.customBossGroups() {
		url, err := adminOptionalImageURL(assetsRoot, group.ImageURL)
		if err != nil {
			return nil, err
		}
		if url != "" {
			assetURLs[url] = struct{}{}
		}
	}
	admin := &API{
		accounts: config.Accounts, business: config.Runtime, operations: config.Operations,
		groups: groups, catalog: catalog, catalogByKey: catalogByKey,
		pastGroups: pastGroups,
		assetsRoot: assetsRoot, assetURLs: assetURLs,
		knownGroups: knownGroups, bossCount: len(knownBosses),
		multiplayerHub: config.Multiplayer, advertiseHost: config.AdvertiseHost,
		gamePort: config.GamePort, logger: config.Logger, progression: config.Progression,
		gachaPresets: gachaPresets, gachaCoverDir: config.GachaCoverDir,
		gachaBannerPaths: config.GachaBanners,
	}
	// Freeze the same catalog identities and metadata exposed by boss-groups.
	// The schedule reads publication policies afresh, without touching players.
	config.Operations.dungeonScheduleGroups = map[string][]AdminBattleGroup{
		"activity": groups, "past": pastGroups,
	}
	if err := admin.validateStoredGachas(); err != nil {
		return nil, err
	}
	if len(config.AssetMaps) > 0 {
		admin.collectionResourceRoot = filepath.Dir(config.AssetMaps[0])
	}
	if policy := config.Operations.playerPolicy.Load(); policy != nil {
		if err := admin.validateTutorialMail(policy.Value.TutorialMail); err != nil {
			return nil, fmt.Errorf("validate saved tutorial mail: %w", err)
		}
	}
	if err := admin.validateSavedMissionRewards(); err != nil {
		return nil, fmt.Errorf("validate saved mission rewards: %w", err)
	}
	if config.Operations.content != nil {
		for _, config := range config.Operations.content.drops {
			if err := admin.validateDropConfig(config); err != nil {
				return nil, fmt.Errorf("saved drop configuration: %w", err)
			}
		}
		for _, shop := range config.Operations.content.shops {
			if shop.Deleted {
				continue
			}
			if err := admin.validateExchange(shop.TradeShopProfile, config.Operations.content.exchangeProfiles()); err != nil {
				return nil, fmt.Errorf("saved exchange configuration: %w", err)
			}
		}
	}
	router := chi.NewRouter()
	router.Use(adminSecurityHeaders)
	router.Use(admin.maintenanceWrites)
	if err := config.Multiplayer.SetMaintenance(config.Operations.MaintenanceState().Enabled); err != nil {
		return nil, err
	}
	router.Get("/api/maintenance", admin.getMaintenance)
	router.Put("/api/maintenance", admin.setMaintenance)
	router.Post("/api/maintenance/cleanup", admin.cleanupOperationalState)
	router.Get("/api/evolution-policy", admin.evolutionEditor)
	router.Put("/api/evolution-policy", admin.saveEvolutionPolicy)
	router.Get("/api/collections", admin.collections)
	router.Put("/api/collections", admin.saveCollections)
	router.Post("/api/collections/export", admin.exportCollections)
	router.Get("/api/custom-cards", admin.customCards)
	router.Get("/api/custom-stamps", admin.customStamps)
	router.Put("/api/custom-stamps", admin.saveCustomStamps)
	router.Post("/api/custom-stamps/export", admin.exportCustomStamps)
	router.Get("/custom-stamps.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(adminCustomStampsJS)
	})
	router.Get("/api/custom-cards/template/{id}", admin.customCardTemplate)
	router.Put("/api/custom-cards", admin.saveCustomCards)
	router.Post("/api/custom-cards/export", admin.exportCustomCards)
	router.Get("/custom-cards.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(adminCustomCardsJS)
	})
	router.Get("/collections.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(adminCollectionsJS)
	})
	router.Get("/api/player-policy", admin.playerPolicy)
	router.Get("/api/player-policy/notice-preview", admin.operations.LocalNotice)
	router.Put("/api/player-policy", admin.savePlayerPolicy)
	router.Get("/api/dungeon-schedule", admin.dungeonSchedule)
	router.Put("/api/dungeon-schedule", admin.saveDungeonSchedule)
	router.Post("/api/dungeon-schedule/preview", admin.previewDungeonSchedule)
	router.Get("/dungeon-schedule.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(adminDungeonScheduleJS)
	})
	router.Get("/api/missions", admin.missions)
	router.Put("/api/missions", admin.saveMissions)
	router.Get("/missions.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(adminMissionsJS)
	})
	router.Get("/player-policy.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write(adminPlayerPolicyJS)
	})
	router.Get("/", admin.index)
	for path, content := range map[string][]byte{"/admin.js": adminJS, "/accounts.js": adminAccountsJS, "/mail.js": adminMailJS, "/settings.js": adminSettingsJS, "/evolution.js": adminEvolutionJS, "/insights.js": adminInsightsJS, "/admin.css": adminCSS} {
		router.Get(path, func(w http.ResponseWriter, _ *http.Request) {
			contentType := "text/javascript; charset=utf-8"
			if strings.HasSuffix(path, ".css") {
				contentType = "text/css; charset=utf-8"
			}
			w.Header().Set("Content-Type", contentType)
			_, _ = w.Write(content)
		})
	}
	router.Get("/favicon.ico", func(writer http.ResponseWriter, _ *http.Request) {
		writer.WriteHeader(http.StatusNoContent)
	})
	router.Get("/operations.js", func(writer http.ResponseWriter, _ *http.Request) {
		writer.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = writer.Write(adminOperationsJS)
	})
	router.Post("/api/mail-preview", admin.mailPreview)
	router.Post("/api/mail-batches/preview", admin.previewMailBatch)
	router.Post("/api/mail-batches", admin.createMailBatch)
	router.Get("/api/mail-batches", admin.listMailBatches)
	router.Get("/api/mail-batches/{batchID}", admin.mailBatchStatus)
	router.Post("/api/mail-batches/{batchID}/run", admin.runMailBatch)
	router.Get("/api/health", admin.health)
	router.Get("/api/cdk", admin.listCDK)
	router.Post("/api/cdk", admin.createCDK)
	router.Put("/api/cdk/{code}/enabled", admin.setCDKEnabled)
	router.Get("/api/cdk/{code}/records", admin.cdkRecords)
	router.Get("/cdk-admin.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(adminCDKJS)
	})
	router.Get("/api/status", admin.status)
	router.Get("/api/settings", admin.runtimeSettings)
	router.Get("/content.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(adminContentJS)
	})
	router.Get("/api/boss-drops", admin.dropEditor)
	router.Get("/api/activity-rewards", admin.activityRewardEditor)
	router.Put("/api/activity-rewards", admin.saveActivityRewards)
	router.Get("/api/boss-rules", admin.bossRules)
	router.Get("/api/boss-names", admin.bossName)
	router.Put("/api/boss-names", admin.saveBossName)
	router.Get("/api/boss-stats", admin.bossStats)
	router.Put("/api/boss-stats", admin.saveBossStats)
	router.Get("/boss-stats.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(adminBossStatsJS)
	})
	router.Get("/api/custom-bosses", admin.customBossCatalog)
	router.Get("/api/custom-boss-skills", admin.customBossSkills)
	router.Get("/api/custom-boss-buffs", admin.customBossBuffs)
	router.Get("/custom-bosses.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(adminCustomBossesJS)
	})
	router.Post("/api/custom-bosses", admin.createCustomBoss)
	router.Put("/api/custom-bosses", admin.saveCustomBoss)
	router.Post("/api/custom-bosses/export", admin.exportCustomBossAppearance)
	router.Get("/api/custom-avatar", admin.customAvatar)
	router.Post("/api/custom-avatar/import", admin.customAvatar)
	router.Put("/api/custom-avatar/save", admin.customAvatar)
	router.Post("/api/custom-avatar/restore", admin.customAvatar)
	router.Post("/api/custom-avatar/preview", admin.customAvatar)
	router.Post("/api/custom-avatar/export", admin.customAvatar)
	router.Get("/custom-avatar.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(customAvatarJS)
	})
	router.Get("/avatar-preview.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(avatarPreviewJS)
	})
	router.Put("/api/boss-rules", admin.saveBossRules)
	router.Put("/api/boss-drops", admin.saveDropEditor)
	router.Get("/api/exchanges", admin.exchangeEditor)
	router.Put("/api/exchanges/{shopID}", admin.saveExchangeEditor)
	router.Delete("/api/exchanges/{shopID}", admin.changeExchangeDeletion)
	router.Post("/api/exchanges/{shopID}/restore", admin.changeExchangeDeletion)
	router.Put("/api/settings", admin.setRuntimeSettings)
	router.Put("/api/item-shop", admin.setItemShop)
	router.Get("/api/accounts", admin.accountList)
	router.Post("/api/accounts/resolve", admin.resolveAccounts)
	router.Get("/api/accounts/{userID}/ban", admin.accountBan)
	router.Post("/api/accounts/{userID}/ban", admin.accountBan)
	router.Get("/api/accounts/{userID}", admin.accountDetail)
	router.Post("/api/accounts/{userID}/grant", admin.grantAccountResources)
	router.Post("/api/accounts/{userID}/mail", admin.sendAccountMail)
	router.Get("/api/accounts/{userID}/mail", admin.listAccountMail)
	router.Post("/api/accounts/{userID}/mail/delete", admin.deleteAccountMail)
	router.Post("/api/accounts/{userID}/credentials", admin.setAccountCredentials)
	router.Delete("/api/accounts/{userID}/credentials", admin.unbindAccount)
	router.Get("/api/catalog", admin.catalogEntries)
	router.Post("/api/catalog/resolve", admin.resolveCatalog)
	router.Get("/assets/{kind}/{file}", admin.catalogAsset)
	router.Get("/api/boss-groups", admin.bossGroups)
	router.Get("/api/boss-policy", admin.bossPolicy)
	router.Put("/api/boss-policy", admin.setBossPolicy)
	router.Get("/api/gacha-editor", admin.gachaEditorList)
	router.Get("/gacha-legacy.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = w.Write(adminGachaLegacyJS)
	})
	router.Post("/api/gacha-pools", admin.createCustomGacha)
	router.Post("/api/gacha-variants", admin.createGachaVariant)
	router.Post("/api/gacha-pools/{gachaID}/{action:delete|restore}", admin.changeCustomGachaDeletion)
	router.Post("/api/gacha-covers", admin.uploadGachaCover)
	router.Get("/gacha-covers/{file}", ServeGachaCover(config.GachaCoverDir))
	router.Post("/api/gacha-create", admin.gachaCreate)
	router.Post("/api/gacha-banner", admin.gachaBannerUpload)
	router.Post("/api/gacha-editor/{action}", admin.gachaEditorAction)
	router.Post("/api/gacha-editor/group/{action:draft|publish|discard}", admin.gachaGroupAction)
	router.Get("/api/gacha-presets", admin.gachaPresetList)
	router.Get("/api/gacha-policy", admin.gachaPolicy)
	router.Put("/api/gacha-policy", admin.setGachaPolicy)
	router.Get("/gacha-assets/{file}", admin.gachaAsset)
	router.Get("/api/audit", admin.audit)
	router.NotFound(func(writer http.ResponseWriter, _ *http.Request) {
		WriteAdminError(writer, http.StatusNotFound, "admin route not found")
	})
	return &cdkAdminHandler{Handler: router, public: admin.cdkPublicRouter(), service: admin}, nil
}
