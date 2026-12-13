export type UiLocale = "tr" | "en";

export function detectInitialLocale(): UiLocale {
  if (typeof window === "undefined") {
    return "en";
  }

  try {
    const langParam = new URLSearchParams(window.location.search)
      .get("lang")
      ?.trim()
      .toLowerCase();
    if (langParam === "tr") return "tr";
    if (langParam === "en") return "en";
  } catch {
    // Ignore malformed query strings
  }

  const browserLang =
    typeof navigator !== "undefined" ? navigator.language?.toLowerCase() : "";
  return browserLang?.startsWith("tr") ? "tr" : "en";
}

export interface UiMessages {
  common: {
    loading: string;
    close: string;
    cancel: string;
  };
  login: {
    checkingSession: string;
    tagline: string;
    featureAuthTitle: string;
    featureAuthBodyPrefix: string;
    featureAuthBodySuffix: string;
    featureGpuPrefix: string;
    featureGpuMiddle: string;
    featureThinkPrefix: string;
    featureThinkSuffix: string;
    featureWatchdogPrefix: string;
    featureWatchdogSuffix: string;
    signInGoogle: string;
    redirectingPkce: string;
    unverifiedHint: string;
    securityFooterLeft: string;
    oauthFallbackError: string;
    authProxyUnreachable: string;
    oauthErrors: Record<string, string>;
  };
  topBar: {
    wsConnectedTooltip: string;
    wsConnectingTooltip: string;
    wsReconnectTooltip: string;
    wsLive: string;
    wsConnecting: string;
    wsDisconnected: string;
    gpuNotConnected: string;
    ramTooltipPrefix: string;
    watchdogTooltip: string;
    refreshTooltip: string;
    refreshAriaLabel: string;
    gpuLockedTooltip: string;
    gpuApproxTooltip: string;
    gpuSelectAriaLabel: string;
    specsLoading: string;
    specsWaiting: string;
    noEligibleHardware: string;
    lockedSuffix: string;
    startRuntime: string;
    starting: string;
    stopRuntime: string;
    stopping: string;
    extBannerPrefix: string;
    extBannerCountLabel: (count: number) => string;
    extBannerDetectedPrefix: string;
    extBannerDeleteSuffix: string;
    idleWarningFallback: string;
    remainingPrefix: string;
    extendTime: string;
    extending: string;
    autoClosedTitle: string;
    notebookLabel: string;
    logLabel: string;
    dismissErrorAriaLabel: string;
    languageToggleAriaLabel: string;
  };
  leftSidebar: {
    googleUserFallback: string;
    unknownPlan: string;
    planUnknownTooltip: string;
    planLabel: string;
    remainingComputeUnits: string;
    logoutTooltip: string;
    logout: string;
    driveNotebooks: string;
    refreshNotebooksTooltip: string;
    searchNotebooksPlaceholder: string;
    loadingNotebooks: string;
    noNotebooksFound: string;
    noMatchingNotebooks: string;
    modelCatalog: string;
    refreshModelsTooltip: string;
    categoryFilterAriaLabel: string;
    categories: {
      all: string;
      uncensored: string;
      cybersec_systems: string;
      thinking: string;
    };
    storageLabel: string;
    changeStorage: string;
    calculatingCatalog: string;
    catalogNotLoaded: string;
    noModelsInCategory: string;
    tagUncensored: string;
    tagUncensoredTooltip: string;
    tagCybersec: string;
    tagCybersecTooltip: string;
    tagSystems: string;
    tagSystemsTooltip: string;
    tagThink: string;
    tagThinkTooltip: string;
    insufficientVram: (gb: string) => string;
    llamaServerActive: string;
    weightLabel: string;
    startGpuFirstTooltip: string;
    downloadingDrive: string;
    downloading: string;
    restart: string;
    downloadAndStart: string;
  };
  centerWorkspace: {
    monacoLoading: string;
    activeContext: string;
    liveTerminal: string;
    onlyErrors: string;
    clearTerminalTooltip: string;
    noTerminalOutput: string;
    liveAgentCellStream: string;
    cellLabel: string;
    loadingNotebookCells: string;
    cellsCount: (count: number) => string;
    noCellsInNotebook: string;
    liveCellStreamReady: string;
    liveCellStreamEmptyPrefix: string;
    liveCellStreamEmptySuffix: string;
    selectDiffAriaLabel: string;
    driveProtectionBadge: string;
    approve: string;
    deny: string;
    deniedInDiffReason: string;
    monacoDiffTitle: string;
    monacoDiffEmptyPrefix: string;
    monacoDiffEmptySuffix: string;
    tabLiveCells: string;
    tabDiffEditor: string;
    tabTerminal: string;
    splitTerminalTooltip: string;
    splitTerminal: string;
  };
  rightAgentPanel: {
    thinking: string;
    thinkingProcess: string;
    waitingReasoning: string;
    criticalDriveProtection: string;
    inspectInDiff: string;
    optionalDenyReason: string;
    approve: string;
    deny: string;
    deniedByUserReason: string;
    aiAgent: string;
    maxTurns: string;
    activeModelLabel: string;
    waitingCompatibleModel: string;
    thinkingLabel: string;
    on: string;
    off: string;
    approvedMode: string;
    autonomousMode: string;
    autonomousNotice: string;
    pendingApprovals: string;
    dismissErrorAriaLabel: string;
    agentReadyTitle: string;
    agentReadyPrefix: string;
    agentReadySuffix: string;
    you: string;
    agent: string;
    turnLabel: string;
    waitingResponse: string;
    contextLabel: string;
    selectModelHint: string;
    promptAriaLabel: string;
    promptPlaceholderConnected: string;
    promptPlaceholderDisconnected: string;
    sendAriaLabel: string;
    sendTooltip: string;
  };
  deployDialog: {
    title: string;
    subtitleSuffix: string;
    closeAriaLabel: string;
    radioGroupAriaLabel: string;
    nvmeAndDriveTitle: string;
    nvmeAndDriveBadge: string;
    driveBenefits: readonly string[];
    driveQuotaPrefix: string;
    driveQuotaMiddle: string;
    driveQuotaSuffix: string;
    nvmeOnlyTitle: string;
    nvmeOnlyBadge: string;
    nvmeOnlyDesc: string;
    rememberForSession: string;
    cancel: string;
    confirm: string;
  };
  externalRuntimeDialog: {
    title: string;
    description: string;
    closeAriaLabel: string;
    detectedSessions: string;
    warningPrefix: string;
    warningSuffix: string;
    cancel: string;
    confirm: string;
    confirmBusy: string;
  };
}

export const UI_TEXT: Record<UiLocale, UiMessages> = {
  tr: {
    common: {
      loading: "Yükleniyor...",
      close: "Kapat",
      cancel: "İptal",
    },
    login: {
      checkingSession: "Oturum doğrulanıyor...",
      tagline: "İzole GPU LLM & Otonom Defter Çalışma Ortamı",
      featureAuthTitle: "Merkezi Auth Proxy + PKCE S256:",
      featureAuthBodyPrefix: "Sıfır istemci sırrı ve şifreli",
      featureAuthBodySuffix: "oturum",
      featureGpuPrefix: "Gerçek",
      featureGpuMiddle: "VRAM algılama ve Colab içi izole",
      featureThinkPrefix: "Canlı",
      featureThinkSuffix:
        "akışı, Monaco Diff inceleme ve gerçek zamanlı hücre yürütme",
      featureWatchdogPrefix: "30 dakikalık Watchdog GPU koruması ve",
      featureWatchdogSuffix: "yazma kilidi",
      signInGoogle: "Google ile Giriş Yap",
      redirectingPkce: "Auth Proxy PKCE akışına yönlendiriliyor...",
      unverifiedHint:
        'İlk girişte Google "Bu uygulama doğrulanmadı" uyarısı çıkarsa Gelişmiş → ColabForge\'a git adımıyla güvenle devam edebilirsiniz.',
      securityFooterLeft: "Sıfır İstemci Sırrı · HttpOnly",
      oauthFallbackError:
        "OAuth yetkilendirmesi tamamlanamadı. Lütfen tekrar deneyin.",
      authProxyUnreachable:
        "Merkezi Auth Proxy giriş uç noktasına ulaşılamadı.",
      oauthErrors: {
        access_denied: "Google giriş izni reddedildi veya iptal edildi.",
        invalid_state:
          "OAuth güvenlik doğrulaması (state) başarısız oldu. Lütfen tekrar deneyin.",
        missing_state:
          "OAuth oturum durumu eksik veya süresi dolmuş. Lütfen tekrar deneyin.",
        missing_code:
          "Google yetkilendirme kodu alınamadı. Lütfen tekrar deneyin.",
        token_exchange_failed:
          "Google oturum belirteci alınırken hata oluştu. Lütfen tekrar deneyin.",
        auth_proxy_error: "Merkezi Auth Proxy doğrulama hatası oluştu.",
        invalid_request: "Geçersiz OAuth giriş isteği.",
        server_error: "Kimlik doğrulama sunucusunda geçici bir hata oluştu.",
      },
    },
    topBar: {
      wsConnectedTooltip: "WebSocket bağlı (/ws/agent)",
      wsConnectingTooltip: "WebSocket bağlanıyor...",
      wsReconnectTooltip: "WebSocket yeniden bağlan",
      wsLive: "Canlı",
      wsConnecting: "Bağlanıyor",
      wsDisconnected: "WS Koptu",
      gpuNotConnected: "GPU Bağlı Değil",
      ramTooltipPrefix: "Gerçek ölçülen sistem RAM (/proc/meminfo):",
      watchdogTooltip: "30 Dakikalık Otomatik GPU Koruma Sayacı",
      refreshTooltip:
        "GPU durumunu ve kullanılabilir Colab seçeneklerini yenile",
      refreshAriaLabel: "GPU durumunu ve seçeneklerini yenile",
      gpuLockedTooltip: "GPU değiştirmek için önce oturumu durdurun",
      gpuApproxTooltip:
        "~ değerler Colab'ın yayınladığı yaklaşık değerlerdir; oturum açılınca gerçek değerler ölçülür.",
      gpuSelectAriaLabel: "Colab GPU, CPU ve High-RAM Seçici",
      specsLoading: "Donanım seçenekleri yükleniyor...",
      specsWaiting: "Donanım Profili Bekleniyor",
      noEligibleHardware: "Uygun donanım bulunamadı",
      lockedSuffix: "(Kilitli)",
      startRuntime: "Oturumu Başlat",
      starting: "Başlatılıyor...",
      stopRuntime: "Oturumu Durdur",
      stopping: "Durduruluyor...",
      extBannerPrefix: "Başka bir tarayıcıda veya harici oturumda",
      extBannerCountLabel: (count) => `${count} açık Colab çalışma zamanı`,
      extBannerDetectedPrefix: "algılandı",
      extBannerDeleteSuffix:
        "ile kapatılacaktır. Buradan yeni bir oturum başlatırsanız mevcut harici oturum kapatılır.",
      idleWarningFallback:
        "25 dakikadır etkinlik algılanmadı. GPU çalışma zamanı 30. dakikada otomatik kapatılacak.",
      remainingPrefix: "Kalan:",
      extendTime: "Süreyi Uzat",
      extending: "Uzatılıyor...",
      autoClosedTitle: "GPU Oturumu 30. Dakikada Otomatik Kapatıldı:",
      notebookLabel: "Defter:",
      logLabel: "Log:",
      dismissErrorAriaLabel: "Hata bildirimini kapat",
      languageToggleAriaLabel: "Arayüz dilini değiştir (Türkçe / English)",
    },
    leftSidebar: {
      googleUserFallback: "Google Kullanıcısı",
      unknownPlan: "Bilinmiyor",
      planUnknownTooltip: "Colab planı belirlenemedi",
      planLabel: "Colab Planı",
      remainingComputeUnits: "Kalan Compute Units",
      logoutTooltip: "Çıkış Yap",
      logout: "Çıkış",
      driveNotebooks: "Drive Defterleri",
      refreshNotebooksTooltip: "Drive defterlerini yenile",
      searchNotebooksPlaceholder: ".ipynb ara...",
      loadingNotebooks: "Defterler yükleniyor...",
      noNotebooksFound: "Google Drive üzerinde .ipynb defteri bulunamadı.",
      noMatchingNotebooks: "Aramayla eşleşen defter yok.",
      modelCatalog: "Model Kataloğu",
      refreshModelsTooltip: "Uyumlu modelleri yenile",
      categoryFilterAriaLabel: "Model kategori filtreleri",
      categories: {
        all: "Tümü",
        uncensored: "Sansürsüz",
        cybersec_systems: "Siber & Sistem",
        thinking: "Thinking",
      },
      storageLabel: "Depolama:",
      changeStorage: "değiştir",
      calculatingCatalog: "Katalog hesaplanıyor...",
      catalogNotLoaded: "Model kataloğu henüz alınmadı.",
      noModelsInCategory: "Seçili kategoride model bulunamadı.",
      tagUncensored: "Sansürsüz",
      tagUncensoredTooltip: "Sansürsüz (Abliterated / Uncensored)",
      tagCybersec: "Siber",
      tagCybersecTooltip: "Siber Güvenlik & Analiz Odaklı",
      tagSystems: "Sistem/DLL",
      tagSystemsTooltip:
        "Sistem Programlama / C++ / DLL / Reverse Engineering",
      tagThink: "Think",
      tagThinkTooltip: "Thinking Mode (<think>) destekli",
      insufficientVram: (gb) => `Yetersiz VRAM (${gb} GB gerekli)`,
      llamaServerActive: "llama-server Aktif",
      weightLabel: "Ağırlık",
      startGpuFirstTooltip: "Model başlatmak için önce GPU oturumu başlatın",
      downloadingDrive: "İndiriliyor / Drive...",
      downloading: "İndiriliyor...",
      restart: "Yeniden Başlat",
      downloadAndStart: "İndir & Başlat",
    },
    centerWorkspace: {
      monacoLoading: "Monaco Diff Editor hazırlanıyor...",
      activeContext: "Aktif Bağlam",
      liveTerminal: "Canlı Terminal",
      onlyErrors: "Sadece Hatalar",
      clearTerminalTooltip: "Terminali temizle",
      noTerminalOutput:
        "Henüz terminal çıktısı yok. Hücre çalıştırıldığında stdout/stderr canlı akacaktır.",
      liveAgentCellStream: "Canlı Ajan Hücre Akışı",
      cellLabel: "Hücre",
      loadingNotebookCells: "Defter hücreleri Google Drive'dan yükleniyor...",
      cellsCount: (count) => `${count} hücre`,
      noCellsInNotebook: "Bu defterde henüz hücre bulunmuyor.",
      liveCellStreamReady: "Canlı Hücre Akışı Hazır",
      liveCellStreamEmptyPrefix: "Sol panelden bir Google Drive",
      liveCellStreamEmptySuffix:
        "defteri açın veya sağ panelden ajana bir görev göndererek canlı kod yürütme akışını izleyin.",
      selectDiffAriaLabel: "İncelenecek dosya farkını seç",
      driveProtectionBadge: "/content/drive Koruması",
      approve: "Onayla",
      deny: "Reddet",
      deniedInDiffReason: "Diff incelemesinde reddedildi",
      monacoDiffTitle: "Monaco Diff Editor",
      monacoDiffEmptyPrefix: "Ajan dosya değişikliği önerdiğinde (",
      monacoDiffEmptySuffix:
        "), önce/sonra farkları burada yüksek kontrastlı karanlık temada açılır.",
      tabLiveCells: "Canlı Hücreler",
      tabDiffEditor: "Diff Editor",
      tabTerminal: "Terminal",
      splitTerminalTooltip: "Alt Canlı Terminal Bölmesini Aç/Kapat",
      splitTerminal: "Bölünmüş Terminal",
    },
    rightAgentPanel: {
      thinking: "Düşünüyor...",
      thinkingProcess: "Düşünme Süreci",
      waitingReasoning: "Akıl yürütme akışı bekleniyor...",
      criticalDriveProtection:
        "KRİTİK: /content/drive Koruması — Manuel Onay Zorunlu",
      inspectInDiff: "Monaco Diff'te İncele",
      optionalDenyReason: "Opsiyonel red gerekçesi...",
      approve: "Onayla",
      deny: "Reddet",
      deniedByUserReason: "Kullanıcı tarafından reddedildi",
      aiAgent: "AI Ajan",
      maxTurns: "Max 10 Tur",
      activeModelLabel: "Aktif Model (Uyumlu)",
      waitingCompatibleModel: "Uyumlu model bekleniyor...",
      thinkingLabel: "Thinking",
      on: "AÇIK",
      off: "KAPALI",
      approvedMode: "Onaylı",
      autonomousMode: "Tam Otonom",
      autonomousNotice:
        "Tam Otonom aktif (/content/workspace). /content/drive yazma işlemleri her zaman manuel onay ister.",
      pendingApprovals: "Onay Bekleyen İzinler",
      dismissErrorAriaLabel: "Hatayı kapat",
      agentReadyTitle: "Colab Ajanı Göreve Hazır",
      agentReadyPrefix: "Bir model başlatıp istem gönderin. Ajan",
      agentReadySuffix:
        "adımlarını canlı akıtır, hücreleri çalıştırır ve dosya değişikliklerini onayınıza sunar.",
      you: "Siz",
      agent: "Ajan",
      turnLabel: "Tur",
      waitingResponse: "Yanıt akışı bekleniyor...",
      contextLabel: "Bağlam:",
      selectModelHint:
        "İstem göndermek için sol panelden uyumlu bir model seçin veya başlatın.",
      promptAriaLabel: "Ajan istemi",
      promptPlaceholderConnected:
        "Ajana talimat verin... (Gönder: Enter, Yeni satır: Shift+Enter)",
      promptPlaceholderDisconnected: "WebSocket bağlantısı bekleniyor...",
      sendAriaLabel: "Mesajı gönder",
      sendTooltip: "Gönder",
    },
    deployDialog: {
      title: "Model nereye kaydedilsin?",
      subtitleSuffix: "modelini başlatmadan önce depolama tercihini seç.",
      closeAriaLabel: "Diyaloğu kapat",
      radioGroupAriaLabel: "Model depolama seçimi",
      nvmeAndDriveTitle: "NVMe + Google Drive Önbelleği",
      nvmeAndDriveBadge: "Kalıcı · Tekrar kullanım için önerilir",
      driveBenefits: [
        "Bir sonraki oturumda Hugging Face'ten yeniden indirme yok; Drive → Colab kopyası Google'ın kendi ağında çok daha hızlıdır.",
        "30 dakikalık otomatik kapanma veya Colab runtime sıfırlanması sonrası model kaybolmaz.",
        "Hugging Face hız sınırlarına ve geçici kesintilerine takılmazsın.",
        "Farklı GPU'larda (T4 / L4 / A100) aynı Drive kopyası yeniden kullanılır.",
        "Model yine Colab yerel NVMe'den (/content/models) çalışır; çıkarım hızında kayıp olmaz.",
      ],
      driveQuotaPrefix: "Google Drive kotandan",
      driveQuotaMiddle:
        "kullanır (ücretsiz hesapta toplam 15 GB). İlk kayıt ek yükleme süresi ister. Dosya Drive'da",
      driveQuotaSuffix: "klasörüne kaydedilir.",
      nvmeOnlyTitle: "Sadece Colab NVMe",
      nvmeOnlyBadge: "Hızlı · Geçici",
      nvmeOnlyDesc:
        "En hızlı yükleme. Oturum kapanınca (veya 30 dk watchdog GPU'yu kapatınca) model silinir; bir sonraki oturumda Hugging Face'ten yeniden indirilir.",
      rememberForSession: "Bu oturum boyunca seçimimi hatırla",
      cancel: "İptal",
      confirm: "İndir & Başlat",
    },
    externalRuntimeDialog: {
      title: "Harici Colab Çalışma Zamanı Açık",
      description:
        "Google hesabınızda ColabForge dışında (başka bir tarayıcı sekmesinde veya harici oturumda) aktif Colab çalışma zamanı algılandı.",
      closeAriaLabel: "Diyaloğu kapat",
      detectedSessions: "Algılanan Harici Oturumlar",
      warningPrefix: "Devam ederseniz Colab MCP",
      warningSuffix:
        "komutu çağrılacak ve diğer tarayıcı/oturumdaki çalışma zamanı kalıcı olarak kapatılacaktır. O oturumdaki kaydedilmemiş RAM verileri ve değişkenler kalıcı olarak silinir.",
      cancel: "Vazgeç",
      confirm: "Diğerini Kapat (delete_runtime) ve Başlat",
      confirmBusy: "Kapatılıyor ve Başlatılıyor...",
    },
  },
  en: {
    common: {
      loading: "Loading...",
      close: "Close",
      cancel: "Cancel",
    },
    login: {
      checkingSession: "Verifying session...",
      tagline: "Isolated GPU LLM & Autonomous Notebook Workspace",
      featureAuthTitle: "Central Auth Proxy + PKCE S256:",
      featureAuthBodyPrefix: "Zero client secrets with encrypted",
      featureAuthBodySuffix: "session",
      featureGpuPrefix: "Real",
      featureGpuMiddle: "VRAM detection and isolated Colab",
      featureThinkPrefix: "Live",
      featureThinkSuffix:
        "streaming, Monaco Diff review, and real-time cell execution",
      featureWatchdogPrefix: "30-minute Watchdog GPU protection and",
      featureWatchdogSuffix: "write lock",
      signInGoogle: "Sign in with Google",
      redirectingPkce: "Redirecting to Auth Proxy PKCE flow...",
      unverifiedHint:
        'If Google shows "This app isn\'t verified" on first sign-in, click Advanced → Go to ColabForge to continue safely.',
      securityFooterLeft: "Zero Client Secret · HttpOnly",
      oauthFallbackError:
        "OAuth authorization could not be completed. Please try again.",
      authProxyUnreachable:
        "Could not reach the Central Auth Proxy login endpoint.",
      oauthErrors: {
        access_denied: "Google sign-in permission was denied or cancelled.",
        invalid_state:
          "OAuth security validation (state) failed. Please try again.",
        missing_state:
          "OAuth session state is missing or expired. Please try again.",
        missing_code:
          "Google authorization code could not be retrieved. Please try again.",
        token_exchange_failed:
          "An error occurred while exchanging the Google session token. Please try again.",
        auth_proxy_error: "Central Auth Proxy verification failed.",
        invalid_request: "Invalid OAuth sign-in request.",
        server_error:
          "A temporary error occurred on the authentication server.",
      },
    },
    topBar: {
      wsConnectedTooltip: "WebSocket connected (/ws/agent)",
      wsConnectingTooltip: "WebSocket connecting...",
      wsReconnectTooltip: "Reconnect WebSocket",
      wsLive: "Live",
      wsConnecting: "Connecting",
      wsDisconnected: "WS Offline",
      gpuNotConnected: "No GPU Connected",
      ramTooltipPrefix: "Measured system RAM (/proc/meminfo):",
      watchdogTooltip: "30-Minute Auto GPU Watchdog Timer",
      refreshTooltip: "Refresh GPU status and available Colab hardware",
      refreshAriaLabel: "Refresh GPU status and hardware options",
      gpuLockedTooltip: "Stop the active runtime first to change GPU",
      gpuApproxTooltip:
        "~ values are approximate Colab specs; actual values are measured once the runtime starts.",
      gpuSelectAriaLabel: "Colab GPU, CPU and High-RAM Selector",
      specsLoading: "Loading hardware specs...",
      specsWaiting: "Waiting for Hardware Profiles",
      noEligibleHardware: "No eligible hardware found",
      lockedSuffix: "(Locked)",
      startRuntime: "Start Runtime",
      starting: "Starting...",
      stopRuntime: "Stop Runtime",
      stopping: "Stopping...",
      extBannerPrefix: "Detected",
      extBannerCountLabel: (count) =>
        `${count} active external Colab ${count === 1 ? "runtime" : "runtimes"}`,
      extBannerDetectedPrefix: "in another browser or session",
      extBannerDeleteSuffix:
        "will terminate the existing external session if you start a new runtime here.",
      idleWarningFallback:
        "No activity detected for 25 minutes. GPU runtime will auto-close at 30 minutes.",
      remainingPrefix: "Remaining:",
      extendTime: "Extend Time",
      extending: "Extending...",
      autoClosedTitle: "GPU Runtime Auto-Closed at 30 Minutes:",
      notebookLabel: "Notebook:",
      logLabel: "Log:",
      dismissErrorAriaLabel: "Dismiss error banner",
      languageToggleAriaLabel: "Switch interface language (Turkish / English)",
    },
    leftSidebar: {
      googleUserFallback: "Google User",
      unknownPlan: "Unknown",
      planUnknownTooltip: "Colab plan could not be determined",
      planLabel: "Colab Plan",
      remainingComputeUnits: "Remaining Compute Units",
      logoutTooltip: "Sign Out",
      logout: "Sign Out",
      driveNotebooks: "Drive Notebooks",
      refreshNotebooksTooltip: "Refresh Drive notebooks",
      searchNotebooksPlaceholder: "Search .ipynb...",
      loadingNotebooks: "Loading notebooks...",
      noNotebooksFound: "No .ipynb notebooks found in Google Drive.",
      noMatchingNotebooks: "No notebooks match your search.",
      modelCatalog: "Model Catalog",
      refreshModelsTooltip: "Refresh compatible models",
      categoryFilterAriaLabel: "Model category filters",
      categories: {
        all: "All",
        uncensored: "Uncensored",
        cybersec_systems: "Cyber & Sys",
        thinking: "Thinking",
      },
      storageLabel: "Storage:",
      changeStorage: "change",
      calculatingCatalog: "Calculating catalog...",
      catalogNotLoaded: "Model catalog not loaded yet.",
      noModelsInCategory: "No models found in this category.",
      tagUncensored: "Uncensored",
      tagUncensoredTooltip: "Uncensored (Abliterated / Uncensored)",
      tagCybersec: "Cyber",
      tagCybersecTooltip: "Cybersecurity & Analysis Focused",
      tagSystems: "Systems/DLL",
      tagSystemsTooltip:
        "Systems Programming / C++ / DLL / Reverse Engineering",
      tagThink: "Think",
      tagThinkTooltip: "Supports Thinking Mode (<think>)",
      insufficientVram: (gb) => `Insufficient VRAM (${gb} GB required)`,
      llamaServerActive: "llama-server Active",
      weightLabel: "Weight",
      startGpuFirstTooltip: "Start a GPU runtime first to deploy a model",
      downloadingDrive: "Downloading / Drive...",
      downloading: "Downloading...",
      restart: "Restart",
      downloadAndStart: "Download & Start",
    },
    centerWorkspace: {
      monacoLoading: "Preparing Monaco Diff Editor...",
      activeContext: "Active Context",
      liveTerminal: "Live Terminal",
      onlyErrors: "Errors Only",
      clearTerminalTooltip: "Clear terminal",
      noTerminalOutput:
        "No terminal output yet. stdout/stderr will stream live as cells execute.",
      liveAgentCellStream: "Live Agent Cell Stream",
      cellLabel: "Cell",
      loadingNotebookCells: "Loading notebook cells from Google Drive...",
      cellsCount: (count) => `${count} ${count === 1 ? "cell" : "cells"}`,
      noCellsInNotebook: "This notebook does not contain any cells yet.",
      liveCellStreamReady: "Live Cell Stream Ready",
      liveCellStreamEmptyPrefix: "Open a Google Drive",
      liveCellStreamEmptySuffix:
        "notebook from the left panel or send a task to the agent on the right to watch live cell execution.",
      selectDiffAriaLabel: "Select file diff to inspect",
      driveProtectionBadge: "/content/drive Protection",
      approve: "Approve",
      deny: "Deny",
      deniedInDiffReason: "Denied during diff review",
      monacoDiffTitle: "Monaco Diff Editor",
      monacoDiffEmptyPrefix: "When the agent proposes a file change (",
      monacoDiffEmptySuffix:
        "), before/after diffs open here in high-contrast dark mode.",
      tabLiveCells: "Live Cells",
      tabDiffEditor: "Diff Editor",
      tabTerminal: "Terminal",
      splitTerminalTooltip: "Toggle Docked Live Terminal Pane",
      splitTerminal: "Split Terminal",
    },
    rightAgentPanel: {
      thinking: "Thinking...",
      thinkingProcess: "Reasoning Process",
      waitingReasoning: "Waiting for reasoning stream...",
      criticalDriveProtection:
        "CRITICAL: /content/drive Protection — Manual Approval Required",
      inspectInDiff: "Inspect in Monaco Diff",
      optionalDenyReason: "Optional denial reason...",
      approve: "Approve",
      deny: "Deny",
      deniedByUserReason: "Denied by user",
      aiAgent: "AI Agent",
      maxTurns: "Max 10 Turns",
      activeModelLabel: "Active Model (Compatible)",
      waitingCompatibleModel: "Waiting for compatible model...",
      thinkingLabel: "Thinking",
      on: "ON",
      off: "OFF",
      approvedMode: "Approved",
      autonomousMode: "Autonomous",
      autonomousNotice:
        "Autonomous mode active (/content/workspace). Writes to /content/drive always require manual approval.",
      pendingApprovals: "Pending Approvals",
      dismissErrorAriaLabel: "Dismiss error",
      agentReadyTitle: "Colab Agent Ready",
      agentReadyPrefix: "Deploy a model and send a prompt. The agent streams",
      agentReadySuffix:
        "steps live, executes cells, and submits file edits for your approval.",
      you: "You",
      agent: "Agent",
      turnLabel: "Turn",
      waitingResponse: "Waiting for response stream...",
      contextLabel: "Context:",
      selectModelHint:
        "Select or deploy a compatible model from the left panel to send a prompt.",
      promptAriaLabel: "Agent prompt",
      promptPlaceholderConnected:
        "Instruct the agent... (Send: Enter, New line: Shift+Enter)",
      promptPlaceholderDisconnected: "Waiting for WebSocket connection...",
      sendAriaLabel: "Send message",
      sendTooltip: "Send",
    },
    deployDialog: {
      title: "Where should the model be stored?",
      subtitleSuffix: "— choose your storage preference before starting.",
      closeAriaLabel: "Close dialog",
      radioGroupAriaLabel: "Model storage selection",
      nvmeAndDriveTitle: "NVMe + Google Drive Cache",
      nvmeAndDriveBadge: "Persistent · Recommended for reuse",
      driveBenefits: [
        "No re-downloading from Hugging Face next session; Drive → Colab copy is much faster over Google's network.",
        "Model is preserved after the 30-minute auto-close or Colab runtime reset.",
        "Avoid Hugging Face rate limits and temporary outages.",
        "Reuse the same Drive copy across different GPUs (T4 / L4 / A100).",
        "Model still runs from local Colab NVMe (/content/models) with zero inference speed loss.",
      ],
      driveQuotaPrefix: "Uses",
      driveQuotaMiddle:
        "of your Google Drive quota (15 GB total on free accounts). Initial save takes extra upload time. Stored in Drive under",
      driveQuotaSuffix: "folder.",
      nvmeOnlyTitle: "Colab NVMe Only",
      nvmeOnlyBadge: "Fast · Ephemeral",
      nvmeOnlyDesc:
        "Fastest startup. Model is deleted when the session closes (or after the 30-min watchdog stops the GPU) and will re-download from Hugging Face next time.",
      rememberForSession: "Remember my choice for this session",
      cancel: "Cancel",
      confirm: "Download & Start",
    },
    externalRuntimeDialog: {
      title: "External Colab Runtime Active",
      description:
        "An active Colab runtime outside ColabForge (in another browser tab or external session) was detected on your Google account.",
      closeAriaLabel: "Close dialog",
      detectedSessions: "Detected External Sessions",
      warningPrefix: "If you continue, Colab MCP",
      warningSuffix:
        "will be called and the runtime in the other browser/session will be permanently terminated. Any unsaved RAM data and variables in that session will be lost.",
      cancel: "Cancel",
      confirm: "Terminate External (delete_runtime) & Start",
      confirmBusy: "Terminating & Starting...",
    },
  },
};

export function getMessages(locale: UiLocale): UiMessages {
  return UI_TEXT[locale];
}
