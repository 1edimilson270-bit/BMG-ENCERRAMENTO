from __future__ import annotations

import logging
import random
import re
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Frame, Page, Playwright, sync_playwright

from models.processo import (
    AndamentoItem,
    DocumentoCausaItem,
    ItemWorkflow,
    LancamentoFinanceiro,
    MensagemItem,
    SnapshotProcesso,
    StatusProcessoInfo,
)

logger = logging.getLogger(__name__)

EXYON_URL = "https://juridico.bancobmg.com.br/Paginas/Principal/Associado/_FSet_Main.asp"


class CausaNaoEncontradaError(Exception):
    """Lançada quando o CIV não aparece na pesquisa do e-Xyon (possível processo migrado ou encerrado)."""

    def __init__(self, civ: str, motivo: str = "") -> None:
        self.civ = civ
        self.motivo = motivo or f"Causa '{civ}' não localizada na pesquisa do e-Xyon (possível processo migrado ou encerrado)."
        super().__init__(self.motivo)


class BloqueioPortalError(Exception):
    """Lançada quando o portal/WAF (ex.: Akamai / HTTP 403 / 429) bloqueia ou limita requisições."""

    def __init__(self, motivo: str = "Portal/Akamai retornou bloqueio ou limite de taxa.") -> None:
        self.motivo = motivo
        super().__init__(motivo)


class ExyonClient:
    """Cliente RPA somente-leitura para o Gestor Jurídico BMG (e-Xyon)."""

    def __init__(
        self,
        cdp_url: str | None = None,
        cdp_port: int | None = None,
        abrir_nova_aba: bool = False,
        url_inicial: str | None = None,
        worker_label: str = "Painel 1",
        headless: bool = False,
        timeout_ms: int = 60_000,
        debug_dir: Path | None = None,
        aguardar_login_callback=None,
    ) -> None:
        self.cdp_url = cdp_url
        self.cdp_port = cdp_port
        self.abrir_nova_aba = abrir_nova_aba
        self.url_inicial = url_inicial
        self.worker_label = worker_label
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.debug_dir = debug_dir
        self.aguardar_login_callback = aguardar_login_callback

        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._owns_browser = False
        self._em_login_manual = False

    def _instalar_handler_dialog(self, page: Page) -> None:
        """Evita crash do driver Node.js (Page.handleJavaScriptDialog: No dialog is showing)."""
        def _on_dialog(dialog) -> None:
            if self._em_login_manual:
                # Durante login manual, deixa o usuário ler e fechar o alert normalmente
                return
            try:
                dialog.accept()
            except Exception:
                pass

        try:
            page.on("dialog", _on_dialog)
        except Exception:
            pass

    def __enter__(self) -> ExyonClient:
        self.iniciar()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.fechar()

    def iniciar(self) -> None:
        self._pw = sync_playwright().start()
        try:
            self._iniciar_interno()
        except Exception:
            try:
                self.fechar()
            except Exception:
                pass
            raise

    def _iniciar_interno(self) -> None:
        assert self._pw is not None

        if self.cdp_url:
            logger.info("[%s] Conectando ao Chrome existente via CDP: %s", self.worker_label, self.cdp_url)
            self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url)
            self._owns_browser = False
            if self.abrir_nova_aba:
                self._context = self._browser.contexts[0]
                self._page = self._context.new_page()
                alvo_url = self.url_inicial or EXYON_URL
                self._page.goto(alvo_url, wait_until="domcontentloaded", timeout=30_000)
            else:
                for ctx in self._browser.contexts:
                    for p in ctx.pages:
                        if "juridico.bancobmg.com.br" in p.url:
                            self._context = ctx
                            self._page = p
                            break
                    if self._page:
                        break
                if not self._page:
                    self._context = self._browser.contexts[0]
                    self._page = self._context.new_page()
                    self._page.goto(EXYON_URL, wait_until="domcontentloaded")
        else:
            logger.info("[%s] Abrindo navegador Playwright para o e-Xyon...", self.worker_label)
            perfil_dir = Path(__file__).resolve().parent.parent / ".session_profile"
            perfil_dir.mkdir(parents=True, exist_ok=True)
            launch_args: list[str] = []
            if self.cdp_port:
                launch_args.append(f"--remote-debugging-port={self.cdp_port}")
            self._context = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(perfil_dir),
                headless=self.headless,
                viewport={"width": 1440, "height": 900},
                args=launch_args,
            )
            self._owns_browser = True
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            if "juridico.bancobmg.com.br" not in self._page.url:
                self._page.goto(EXYON_URL, wait_until="domcontentloaded")

        self._page.set_default_timeout(self.timeout_ms)
        self._instalar_handler_dialog(self._page)
        if self._context is not None and not self.abrir_nova_aba:
            try:
                self._context.on("page", self._instalar_handler_dialog)
            except Exception:
                pass
        self._aguardar_autenticacao()

    def fechar(self) -> None:
        try:
            if self.abrir_nova_aba and self._page is not None:
                try:
                    self._page.close()
                except Exception:
                    pass
            elif self._owns_browser:
                if self._context:
                    try:
                        self._context.close()
                    except Exception:
                        pass
                elif self._browser:
                    try:
                        self._browser.close()
                    except Exception:
                        pass
        finally:
            if self._pw:
                try:
                    self._pw.stop()
                except Exception:
                    pass
            self._pw = None
            self._browser = None
            self._context = None
            self._page = None

    @property
    def page(self) -> Page:
        assert self._page is not None, "ExyonClient não foi iniciado."
        return self._page

    def _aguardar_autenticacao(self) -> None:
        """Se o usuário ainda não fez login + CAPTCHA, pausa e aguarda conclusão manual."""
        # Em abas paralelas (Painel 2..5), o frameset carrega assincronamente após domcontentloaded:
        # aguarda até 25s sem NUNCA travar em input()!
        if self.abrir_nova_aba:
            deadline_aux = time.time() + 25.0
            while time.time() < deadline_aux:
                self._tentar_selecionar_unidade()
                if self._localizar_pagina_autenticada():
                    logger.info("[%s] Aba paralela autenticada na URL: %s", self.worker_label, self.page.url)
                    return
                time.sleep(0.5)
            frames = [f.name for f in self.page.frames]
            raise RuntimeError(
                f"[{self.worker_label}] Aba paralela não carregou o frameset autenticado (FraMenu) em 25s. "
                f"URL: {self.page.url} | Frames: {frames}"
            )

        # Para o Painel 1, dá até 2s para frameset carregar caso o cookie de sessão já esteja ativo
        for _ in range(4):
            self._tentar_selecionar_unidade()
            if self._localizar_pagina_autenticada():
                logger.info("Sessão no e-Xyon já está autenticada.")
                return
            time.sleep(0.5)

        if self.aguardar_login_callback is not None:
            logger.info("Aguardando confirmação de login + CAPTCHA pela interface web...")
            self._em_login_manual = True
            try:
                self.aguardar_login_callback()
            finally:
                self._em_login_manual = False
        else:
            print("\n" + "=" * 70)
            print("AÇÃO NECESSÁRIA NO NAVEGADOR:")
            print("1. Faça login e resolva o CAPTCHA no Gestor Jurídico BMG (clique em OK).")
            print("2. Pode parar na tela de Unidade ou já clicar em Entrar.")
            print("3. Volte aqui e pressione ENTER para continuar.")
            print("=" * 70)
            input()

        deadline = time.time() + 15.0
        while time.time() < deadline:
            self._tentar_selecionar_unidade()
            if self._localizar_pagina_autenticada():
                logger.info("Autenticação confirmada na URL: %s", self.page.url)
                return
            time.sleep(0.5)

        urls = [p.url for p in self._context.pages] if self._context else [self.page.url]
        frames = [f.name for f in self.page.frames]
        raise RuntimeError(
            f"Sessão do e-Xyon não parece autenticada (frame FraMenu não encontrado). "
            f"Abas abertas: {urls} | Frames na aba atual: {frames}"
        )

    def _tentar_selecionar_unidade(self, codigo_unidade: str = "106") -> None:
        """Se estiver na tela de seleção de unidade (ex: 106 - CIVEL), seleciona e clica em Entrar."""
        paginas = [self.page] if self.abrir_nova_aba else (list(self._context.pages) if self._context else [self.page])
        for p in paginas:
            try:
                btn_entrar = p.get_by_role("button", name="Entrar")
                if btn_entrar.count() > 0 and btn_entrar.first.is_visible():
                    selects = p.locator("select")
                    if selects.count() > 0:
                        logger.info("[%s] Tela de unidade detectada — selecionando unidade %s...", self.worker_label, codigo_unidade)
                        selects.first.select_option(codigo_unidade)
                        btn_entrar.first.click()
                        p.wait_for_load_state("domcontentloaded", timeout=15_000)
                        time.sleep(1.0)
                        self._page = p
                        return
            except Exception:
                continue

    def _localizar_pagina_autenticada(self) -> bool:
        """Procura o frame FraMenu (somente na própria aba se abrir_nova_aba=True)."""
        paginas = [self.page] if self.abrir_nova_aba else (list(self._context.pages) if self._context else [self.page])
        for p in paginas:
            try:
                for f in p.frames:
                    if f.name == "FraMenu":
                        self._page = p
                        self._page.set_default_timeout(self.timeout_ms)
                        return True
            except Exception:
                continue
        return False

    def keep_alive(self) -> bool:
        """
        Envia um ping leve autenticado dentro da sessão do e-Xyon para impedir
        queda por inatividade (timeout de sessão ASP), sem interferir na tela.
        Retorna True se a sessão continua ativa, False se expirou.
        """
        if not self._localizar_pagina_autenticada():
            logger.warning("Keep-alive: frame FraMenu não encontrado — sessão pode ter expirado.")
            return False

        try:
            resultado = self.page.evaluate(
                """async () => {
                    const urls = [
                        '/paginas/Principal/Associado/robo.asp',
                        '/Paginas/Principal/Associado/SubMenuTop.asp'
                    ];
                    for (const u of urls) {
                        try {
                            const r = await fetch(u + '?ka=' + Date.now(), {
                                credentials: 'include',
                                cache: 'no-store'
                            });
                            const text = await r.text();
                            const urlFinal = (r.url || '').toLowerCase();
                            const caiuLogin = urlFinal.includes('logon') || urlFinal.includes('login') || /txtRespDesafio|Informe seu usu[áa]rio/i.test(text);
                            if (r.ok && !caiuLogin) {
                                return { ok: true, status: r.status, url: u };
                            }
                            if (caiuLogin) {
                                return { ok: false, motivo: 'Redirecionado para login' };
                            }
                        } catch (e) {
                            continue;
                        }
                    }
                    return { ok: false, motivo: 'Falha ao pingar endpoints de keep-alive' };
                }"""
            )
            if resultado and resultado.get("ok"):
                logger.info("Keep-alive e-Xyon OK (%s).", resultado.get("url"))
                return True
            logger.warning("Keep-alive detectou sessão expirada: %s", resultado)
            return False
        except Exception as exc:
            logger.warning("Erro no keep-alive do e-Xyon: %s", exc)
            return False

    def _find_frame(self, name: str) -> Frame | None:
        for frame in self.page.frames:
            if frame.name == name:
                return frame
        return None

    def _find_frame_with_selector(self, selector: str, timeout_s: float = 15.0) -> Frame:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            for frame in self.page.frames:
                try:
                    if frame.locator(selector).count() > 0:
                        return frame
                except Exception:
                    continue
            time.sleep(0.3)
        raise TimeoutError(f"Nenhum frame contém o seletor '{selector}' após {timeout_s}s.")

    def _require_frame(self, name: str, timeout_s: float = 15.0) -> Frame:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            frame = self._find_frame(name)
            if frame is not None:
                return frame
            time.sleep(0.25)
        disponiveis = [(f.name, f.url) for f in self.page.frames]
        raise TimeoutError(f"Frame '{name}' não encontrado no e-Xyon após {timeout_s}s. Frames ativos: {disponiveis}")

    def _salvar_debug(self, civ: str, nome: str, html: str) -> None:
        if not self.debug_dir:
            return
        pasta = self.debug_dir / civ
        pasta.mkdir(parents=True, exist_ok=True)
        (pasta / f"{nome}.html").write_text(html, encoding="utf-8", errors="replace")

    def garantir_tela_pesquisa_causa(self) -> None:
        """Navega por FraMenu -> Jurídico -> Pesquisa Causa (sem fechar Jurídico se já estiver expandido)."""
        self.page.wait_for_load_state("domcontentloaded")
        menu = self.page.frame_locator('iframe[name="FraMenu"]')
        link_pesquisa = menu.get_by_role("link", name="Pesquisa Causa")
        ja_visivel = False
        try:
            ja_visivel = link_pesquisa.count() > 0 and link_pesquisa.first.is_visible()
        except Exception:
            ja_visivel = False

        if not ja_visivel:
            logger.info("Navegando em FraMenu -> Jurídico -> Pesquisa Causa...")
            link_juridico = menu.get_by_role("link", name="Jurídico")
            link_juridico.wait_for(state="visible", timeout=20_000)
            link_juridico.click()
            try:
                link_pesquisa.wait_for(state="visible", timeout=6_000)
            except Exception:
                # Se o menu acabou de fechar por um clique duplo/estado anterior, clica novamente para abrir
                link_juridico.click()
                link_pesquisa.wait_for(state="visible", timeout=15_000)
        else:
            logger.info("Submenu 'Pesquisa Causa' já visível em FraMenu — clicando direto...")

        link_pesquisa.first.click()
        self._find_frame_with_selector("#cmbBusca", timeout_s=20.0)

    def abrir_causa(self, civ: str) -> dict[str, str]:
        """
        Busca a causa pelo CIV, abre a causa e seleciona o processo na árvore à esquerda.
        Otimização: se já estivermos dentro da tela de consulta (Frame_Cliente com #txtNuCausa),
        faz a troca direta pela caixa 'Causa [CIV] [Ok]' sem voltar ao menu Pesquisa Causa!
        """
        civ_limpo = civ.strip().upper()

        # Caminho rápido: se Frame_Cliente já está carregado, busca direto em #txtNuCausa + Ok
        frame_cli_existente = self._find_frame("Frame_Cliente")
        usou_atalho = False
        if frame_cli_existente is not None:
            try:
                if frame_cli_existente.locator("#txtNuCausa").count() > 0:
                    atual = self._ler_dados_cabecalho(frame_cli_existente)
                    if atual.get("civ", "").upper() == civ_limpo and self._find_frame("fraFichas") is not None:
                        logger.info("Causa %s já está aberta.", civ_limpo)
                        return atual

                    logger.info("Troca rápida via caixa Causa [CIV] [Ok] para %s...", civ_limpo)
                    frame_cli_existente.fill("#txtNuCausa", civ_limpo)
                    try:
                        frame_cli_existente.click("#btOKId", timeout=3000)
                    except Exception:
                        frame_cli_existente.evaluate("() => btOkId_OnClick()")
                    # Aguarda qualquer frame atualizar para o novo CIV (Nu_Causa=CIV... ou cd_Causa=CIV...)
                    deadline = time.time() + 4.5
                    while time.time() < deadline:
                        for f in self.page.frames:
                            u = (f.url or "").upper()
                            if f"NU_CAUSA={civ_limpo}" in u or f"CD_CAUSA={civ_limpo}" in u:
                                usou_atalho = True
                                break
                        if usou_atalho:
                            break
                        time.sleep(0.2)
            except Exception as exc:
                logger.info("Atalho direto indisponível (%s), usando Pesquisa Causa...", exc)

        if not usou_atalho:
            # 1. Vai para Pesquisa Causa (Jurídico -> Pesquisa Causa)
            self.garantir_tela_pesquisa_causa()

            # 2. Seleciona busca por Causa ("C"), preenche o CIV e clica em Pesquisar
            fra_pesq = self._find_frame_with_selector("#cmbBusca", timeout_s=15.0)
            logger.info("Pesquisando causa %s...", civ_limpo)
            fra_pesq.locator("#cmbBusca").select_option("C")
            fra_pesq.locator("#txtPesquisa").fill(civ_limpo)
            fra_pesq.get_by_role("button", name="Pesquisar").click()

            # 3. Aguarda o resultado aparecer na tabela (ou detecta rapidamente 'nenhum registro')
            logger.info("Aguardando resultado de %s na lista...", civ_limpo)
            seletor_resultado = f"a:has-text('{civ_limpo}'), td:has-text('{civ_limpo}')"
            deadline = time.time() + 14.0
            clicou_resultado = False
            while time.time() < deadline and not clicou_resultado:
                for frame in self.page.frames:
                    if frame == fra_pesq:
                        continue
                    try:
                        loc = frame.locator(seletor_resultado)
                        if loc.count() > 0 and loc.first.is_visible():
                            logger.info("Resultado encontrado no frame '%s' — clicando...", frame.name)
                            loc.first.click()
                            clicou_resultado = True
                            break
                        # Detecção rápida de resultado vazio (evita esperar timeout completo)
                        if "pesquisa_resultado" in frame.url.lower():
                            txt_res = (frame.evaluate("() => document.body ? document.body.innerText : ''") or "").upper()
                            if "NENHUM REGISTRO" in txt_res or "0 REGISTRO" in txt_res or "NÃO FORAM ENCONTRADOS" in txt_res:
                                raise CausaNaoEncontradaError(civ_limpo)
                    except CausaNaoEncontradaError:
                        raise
                    except Exception:
                        continue
                if not clicou_resultado:
                    time.sleep(0.3)

            if not clicou_resultado:
                raise CausaNaoEncontradaError(civ_limpo)

        # 4. Aguarda a árvore de serviços (arvore_servicos.asp) e expande PROCESSO [n] -> clica no processo
        self._selecionar_processo_na_arvore(civ_limpo)

        # 5. Aguarda fraFichas carregar com as abas do processo (STTTxt, FINTxt, etc.)
        self._aguardar_causa_carregada(civ_limpo)
        frame_cli = self._require_frame("Frame_Cliente")
        return self._ler_dados_cabecalho(frame_cli)

    def _selecionar_processo_na_arvore(self, civ: str) -> None:
        """Expande 'PROCESSO [n]' na árvore à esquerda (arvore_servicos.asp) e clica no link do número do processo."""
        fra_arvore: Frame | None = None
        deadline = time.time() + 25.0
        while time.time() < deadline and fra_arvore is None:
            for f in self.page.frames:
                try:
                    if "arvore_servicos.asp" in f.url.lower() or f.name == "Frame_Processo":
                        fra_arvore = f
                        break
                    if f.get_by_text(re.compile(r"PROCESSO\s*\[\d+\]", re.IGNORECASE)).count() > 0:
                        fra_arvore = f
                        break
                except Exception:
                    continue
            if fra_arvore is None:
                time.sleep(0.3)

        if fra_arvore is None:
            disponiveis = [(f.name, f.url) for f in self.page.frames]
            raise TimeoutError(f"Árvore de serviços (PROCESSO) não encontrada para {civ}. Frames: {disponiveis}")

        fra_arvore.wait_for_load_state("domcontentloaded")
        time.sleep(0.35)

        logger.info("Expandindo PROCESSO na árvore da causa %s (frame='%s')...", civ, fra_arvore.name)
        no_processo = fra_arvore.get_by_text(re.compile(r"PROCESSO\s*\[\d+\]", re.IGNORECASE)).first
        no_processo.wait_for(state="visible", timeout=15_000)
        no_processo.click()
        time.sleep(0.45)

        # Clica no link do número do processo (ex: 50097304320248210035)
        links = fra_arvore.locator("a")
        clicou = False
        for i in range(links.count()):
            link = links.nth(i)
            txt = (link.inner_text() or "").strip()
            if re.search(r"\d{7,}", txt):
                logger.info("Selecionando processo na árvore: %s", txt)
                link.click()
                clicou = True
                break

        if not clicou:
            # Tenta clicar no ícone [+] da mesma linha de PROCESSO caso o texto não tenha expandido
            fra_arvore.evaluate(
                """() => {
                    const imgs = Array.from(document.querySelectorAll('img'));
                    for (const img of imgs) {
                        const row = img.closest('tr, div, td');
                        if (row && /PROCESSO\\s*\\[\\d+\\]/i.test(row.innerText || '')) {
                            img.click();
                        }
                    }
                }"""
            )
            time.sleep(0.8)
            links = fra_arvore.locator("a")
            for i in range(links.count()):
                link = links.nth(i)
                txt = (link.inner_text() or "").strip()
                if re.search(r"\d{7,}", txt):
                    logger.info("Selecionando processo na árvore (após expandir ícone): %s", txt)
                    link.click()
                    clicou = True
                    break

        if not clicou:
            raise RuntimeError(f"Nenhum link de número de processo encontrado em 'PROCESSO' na causa {civ}.")

    def _ler_dados_cabecalho(self, frame_cli: Frame) -> dict[str, str]:
        url = frame_cli.url
        m_civ = re.search(r"Nu_Causa=([^&]+)", url, re.IGNORECASE)
        civ_url = m_civ.group(1) if m_civ else ""
        parte_contraria = frame_cli.evaluate("() => document.getElementById('txtNome')?.value || ''")
        parte_pro = frame_cli.evaluate("() => document.getElementById('txtNome_Pro')?.value || ''")

        fra_fichas = self._find_frame("fraFichas")
        id_servico = ""
        if fra_fichas:
            m_serv = re.search(r"id_Servico=(\d+)", fra_fichas.url, re.IGNORECASE)
            if m_serv:
                id_servico = m_serv.group(1)

        # Extrai CPF e metadados extras (CNJ, Comarca/UF, Vara, Valor, Tipo de Ação) sem cliques extras
        cpf = ""
        extras = {
            "numero_processo": "",
            "comarca_uf": "",
            "vara": "",
            "valor_causa": "",
            "tipo_acao": "",
        }
        fra_novo = self._find_frame("Frame_Novo_Processo")
        if fra_novo:
            try:
                onclick_doc = fra_novo.locator("#btnDocumento").get_attribute("onclick") or ""
                m_cpf = re.search(r"VerDocumentos\([^,]+,\s*'([^']*)'\)", onclick_doc)
                if m_cpf:
                    cpf = m_cpf.group(1).strip()
            except Exception:
                pass
            try:
                lidos = fra_novo.evaluate(
                    """() => {
                        const out = { numero_processo: '', comarca_uf: '', vara: '', valor_causa: '', tipo_acao: '' };
                        const txt = (document.body?.innerText || '').replace(/\\s+/g, ' ');
                        const mCnj = txt.match(/\\b\\d{7}-\\d{2}\\.\\d{4}\\.\\d\\.\\d{2}\\.\\d{4}\\b/);
                        if (mCnj) out.numero_processo = mCnj[0];
                        for (const el of document.querySelectorAll('input[type=text], input[readonly], select')) {
                            const key = ((el.name || '') + ' ' + (el.id || '')).toLowerCase();
                            const val = el.tagName === 'SELECT'
                                ? (el.options[el.selectedIndex]?.text || '').trim()
                                : (el.value || '').trim();
                            if (!val || val === 'Selecione' || val === '--') continue;
                            if (!out.numero_processo && /processo|cnj|nu_proc/i.test(key) && /\\d{7}/.test(val)) out.numero_processo = val;
                            if (!out.comarca_uf && /comarca|cidade|uf/i.test(key)) out.comarca_uf = val;
                            if (!out.vara && /vara|for[ou]|juizado/i.test(key)) out.vara = val;
                            if (!out.valor_causa && /valor.*causa|vl_causa/i.test(key)) out.valor_causa = val;
                            if (!out.tipo_acao && /acao|produto|reclamacao|assunto|carteira/i.test(key)) out.tipo_acao = val;
                        }
                        return out;
                    }"""
                )
                if isinstance(lidos, dict):
                    extras.update({k: (v or "").strip() for k, v in lidos.items() if k in extras})
            except Exception:
                pass

        nu_atendimento = "1"
        if fra_fichas:
            m_atd = re.search(r"nu_Atendimento=(\d+)", fra_fichas.url, re.IGNORECASE)
            if m_atd:
                nu_atendimento = m_atd.group(1)

        return {
            "civ": civ_url,
            "parte_contraria": parte_contraria.strip(),
            "parte_pro": parte_pro.strip(),
            "id_servico": id_servico,
            "nu_atendimento": nu_atendimento,
            "cpf": cpf,
            **extras,
        }

    def _aguardar_causa_carregada(self, civ: str, timeout_s: float = 25.0) -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            fra_fichas = self._find_frame("fraFichas")
            fra_vazio = self._find_frame("fraVazio")
            if fra_fichas and civ.upper() in fra_fichas.url.upper():
                try:
                    if fra_fichas.locator("#STTTxt").count() > 0 or fra_fichas.locator("#FINTxt").count() > 0:
                        fra_fichas.wait_for_load_state("domcontentloaded", timeout=5000)
                        if fra_vazio and fra_vazio.url and fra_vazio.url != "about:blank":
                            time.sleep(0.8)
                            return
                except Exception:
                    pass
            time.sleep(0.3)
        raise TimeoutError(f"Tempo esgotado aguardando carregamento das abas da causa {civ}.")

    def _selecionar_ficha(self, tab_id: str, url_esperada_sub: str, timeout_s: float = 35.0) -> Frame:
        """Troca a aba em fraFichas (ex: STTTxt, FINTxt, WKFTxt, MSGTxt, ANDATxt) e aguarda fraVazio."""
        fra_fichas = self._require_frame("fraFichas", timeout_s=20.0)
        aba = fra_fichas.locator(f"#{tab_id}").first
        aba.wait_for(state="visible", timeout=15_000)
        logger.info("Abrindo aba '%s'...", tab_id)
        try:
            aba.click(timeout=5000)
        except Exception:
            fra_fichas.evaluate(
                "(id) => { const el = document.getElementById(id); if (el) el.click(); }",
                tab_id,
            )

        deadline = time.time() + timeout_s
        retentativas = 0
        ultimo_clique = time.time()
        while time.time() < deadline:
            fra_vazio = self._find_frame("fraVazio")
            if fra_vazio and url_esperada_sub.lower() in fra_vazio.url.lower():
                try:
                    fra_vazio.wait_for_load_state("domcontentloaded", timeout=10_000)
                    time.sleep(0.3)
                    return fra_vazio
                except Exception:
                    pass
            if retentativas < 3 and (time.time() - ultimo_clique) > 2.5:
                retentativas += 1
                ultimo_clique = time.time()
                try:
                    logger.info("Reclicando na aba '%s' (tentativa %d)...", tab_id, retentativas)
                    fra_fichas = self._require_frame("fraFichas")
                    fra_fichas.locator(f"#{tab_id}").first.click()
                except Exception:
                    pass
            time.sleep(0.2)

        fra_vazio = self._find_frame("fraVazio")
        url_atual = fra_vazio.url if fra_vazio else "None"
        raise TimeoutError(
            f"Aba '{tab_id}' não carregou '{url_esperada_sub}' em fraVazio (URL atual: {url_atual})."
        )

    def coletar_snapshot_sem_pagamento(self, civ: str, parar_se_encerrado: bool = True) -> SnapshotProcesso:
        """
        Coleta todas as abas necessárias para a avaliação completa de Encerramento.
        Usa o modo RÁPIDO (fetch autenticado em memória para Status, Financeiro, Andamentos e Documentos)
        com fallback automático para navegação em aba quando necessário.
        """
        cab = self.abrir_causa(civ)
        snap = SnapshotProcesso(
            civ=civ.strip().upper(),
            parte_contraria=cab["parte_contraria"],
            parte_pro=cab["parte_pro"],
            id_servico=cab["id_servico"],
            cpf=cab.get("cpf", ""),
            numero_processo=cab.get("numero_processo", ""),
            comarca_uf=cab.get("comarca_uf", ""),
            vara=cab.get("vara", ""),
            valor_causa=cab.get("valor_causa", ""),
            tipo_acao=cab.get("tipo_acao", ""),
        )
        nu_atd = cab.get("nu_atendimento") or "1"
        cpf = cab.get("cpf") or ""

        # 1. Status (modo rápido HTTP -> fallback UI)
        try:
            snap.status = self._coletar_status_http(snap.civ, nu_atd)
        except Exception as exc:
            logger.info("Fallback UI para Status (%s)", exc)
            snap.status = self.coletar_status(snap.civ)

        if parar_se_encerrado and snap.status and not snap.status.ativo:
            logger.info("Causa %s já não está ativa (%s). Encerrando coleta antecipadamente.", snap.civ, snap.status.situacao_bruta)
            return snap

        # 2. Financeiro (HTTP rápido paginado -> fallback UI)
        try:
            snap.financeiro = self._coletar_financeiro_http(snap.civ, nu_atd)
        except Exception as exc:
            logger.info("Fallback UI para Financeiro (%s)", exc)
            snap.financeiro = self.coletar_financeiro(snap.civ)

        # 3. Workflow (jqGrid ASP.NET)
        snap.workflows = self.coletar_workflows(snap.civ)

        # 4. Mensagens (HTTP direto via Mensagem.asp -> fallback UI)
        try:
            snap.mensagens = self._coletar_mensagens_http(snap.civ, nu_atd)
        except Exception as exc:
            logger.info("Fallback UI para Mensagens (%s)", exc)
            snap.mensagens = self.coletar_mensagens(snap.civ)

        # 5. Andamentos (HTTP rápido paginado -> fallback UI)
        try:
            snap.andamentos = self._coletar_andamentos_http(snap.civ, nu_atd, snap.id_servico)
        except Exception as exc:
            logger.info("Fallback UI para Andamentos (%s)", exc)
            snap.andamentos = self.coletar_andamentos(snap.civ)

        # 6. Documentos da Causa (HTTP rápido sem abrir popup -> fallback UI)
        try:
            snap.documentos_causa = self._coletar_documentos_http(snap.civ, cpf)
        except Exception as exc:
            logger.info("Fallback UI para Documentos (%s)", exc)
            snap.documentos_causa = self.coletar_documentos_causa(snap.civ)

        return snap

    def _fetch_html_exyon(self, url_relativa: str) -> str:
        """Faz GET autenticado dentro do contexto da página com pausa suave para evitar sobrecarga/rate-limit."""
        time.sleep(random.uniform(0.75, 1.35))
        res = self.page.evaluate(
            """async (url) => {
                const resp = await fetch(url, { credentials: 'include', cache: 'no-store' });
                const buf = await resp.arrayBuffer();
                let txt = new TextDecoder('iso-8859-1').decode(buf);
                if (/charset=utf-8/i.test(resp.headers.get('content-type') || '')) {
                    txt = new TextDecoder('utf-8').decode(buf);
                }
                return { status: resp.status, txt };
            }""",
            url_relativa,
        )
        status = int(res.get("status") or 0)
        txt = res.get("txt") or ""
        head = txt[:1500].lower()
        if status in (403, 429) or "akamai" in head or "blocked your request" in head or "access denied" in head:
            raise BloqueioPortalError(
                f"Portal/Akamai bloqueou ou limitou a requisição (HTTP {status}). Coleta interrompida por segurança."
            )
        return txt

    def _coletar_status_http(self, civ: str, nu_atd: str) -> StatusProcessoInfo:
        url = (
            f"/Paginas/Prontuario_Juridico/Gerencia_Atendimento/Consulta_Atendimento/"
            f"Frame_Detalhe/Processo/Encerramento/encerramento_servico.asp"
            f"?Nu_Causa={civ}&nu_Atendimento={nu_atd}&cd_Tipo_Atendimento=PRO&Tela_Origem=Ficha"
        )
        html = self._fetch_html_exyon(url)
        self._salvar_debug(civ, "01_status", html)
        dados = self.page.evaluate(
            """(html) => {
                const doc = new DOMParser().parseFromString(html, 'text/html');
                const campos = {};
                for (const sel of doc.querySelectorAll('select')) {
                    const key = sel.name || sel.id || 'select';
                    const opt = sel.querySelector('option[selected]') || sel.options[sel.selectedIndex];
                    campos[key] = opt ? opt.textContent.trim() : '';
                }
                return { campos, texto: (doc.body?.textContent || '').replace(/\\s+/g, ' ').trim() };
            }""",
            html,
        )
        campos = dados["campos"]
        cmb_status = (campos.get("cmb_Status") or "").strip().upper()
        if not cmb_status:
            raise ValueError("cmb_Status não encontrado via HTTP")
        return StatusProcessoInfo(situacao_bruta=cmb_status, ativo=(cmb_status == "ATIVO"), detalhes=campos)

    def _coletar_financeiro_http(self, civ: str, nu_atd: str) -> list[LancamentoFinanceiro]:
        lancamentos: list[LancamentoFinanceiro] = []
        codigos_vistos: set[str] = set()
        pagina = 1
        while pagina <= 20:
            url = (
                f"/Paginas/Financeiro/Lancamento/Lancto_Financeiro.asp"
                f"?cd_Causa={civ}&nu_Atendimento={nu_atd}&cd_Tipo_Atendimento=PRO&page={pagina}&Permissao=0"
            )
            html = self._fetch_html_exyon(url)
            self._salvar_debug(civ, f"02_financeiro_p{pagina}", html)
            extraidos = self.page.evaluate(
                """(html) => {
                    const doc = new DOMParser().parseFromString(html, 'text/html');
                    const results = [];
                    for (const t of doc.querySelectorAll('table')) {
                        const txt = t.textContent || '';
                        if (!txt.includes('Cod Lancto:') || !txt.includes('Tipo de Lancto:')) continue;
                        if ((txt.match(/Cod Lancto:/g) || []).length > 1) continue;
                        const getVal = (label) => {
                            const cells = Array.from(t.querySelectorAll('td, th'));
                            for (let i = 0; i < cells.length; i++) {
                                const c = (cells[i].textContent || '').replace(/\\s+/g, ' ').trim();
                                if (c === label || c.startsWith(label)) {
                                    const inline = c.slice(label.length).trim();
                                    if (inline) return inline;
                                    if (cells[i + 1]) return (cells[i + 1].textContent || '').replace(/\\s+/g, ' ').trim();
                                }
                            }
                            return '';
                        };
                        const parentRow = t.closest('tr');
                        const rowText = parentRow ? (parentRow.textContent || '') : txt;
                        const mStatus = rowText.match(/\\b(Finalizado|Cancelado|Pendente|Aprovado|Reprovado|Aguardando[^\\n]*)\\b/i);
                        const mDocs = rowText.match(/\\((\\d+)\\)/);
                        results.push({
                            cod_lancto: getVal('Cod Lancto:'),
                            tipo_lancto: getVal('Tipo de Lancto:'),
                            natureza_lancto: getVal('Natureza do Lancto:'),
                            forma_pagamento: getVal('Forma de Pagamento:'),
                            estorno: getVal('Estorno:'),
                            data_pagamento: getVal('Data de Pagamento:'),
                            valor: getVal('Valor:'),
                            justificativa: getVal('Justificativa:'),
                            valor_dano_material: getVal('Valor Dano Material:'),
                            valor_dano_moral: getVal('Valor Dano Moral:'),
                            valor_multa: getVal('Valor Multa:'),
                            valor_astreinte: getVal('Valor Astreinte:'),
                            valor_honorarios: getVal('Honorários:'),
                            valor_credito_compensado: getVal('Vl. Crédito Compensado:'),
                            saldo_atualizado: getVal('Saldo Atualizado:'),
                            procedimento: getVal('Procedimento:'),
                            fonte_pagadora: getVal('Fonte Pagadora:'),
                            status: mStatus ? mStatus[1].trim() : '',
                            qtd_docs: mDocs ? parseInt(mDocs[1], 10) : 0,
                        });
                    }
                    return { results, totalLinks: Array.from(doc.querySelectorAll('a')).map(a => a.textContent.trim()) };
                }""",
                html,
            )
            novos = 0
            for item in extraidos["results"]:
                cod = item.get("cod_lancto") or ""
                if cod and cod in codigos_vistos:
                    continue
                if cod:
                    codigos_vistos.add(cod)
                lancamentos.append(LancamentoFinanceiro(pagina=pagina, **item))
                novos += 1
            if novos == 0 or str(pagina + 1) not in extraidos["totalLinks"]:
                break
            pagina += 1
        return lancamentos

    def _coletar_andamentos_http(self, civ: str, nu_atd: str, id_servico: str) -> list[AndamentoItem]:
        andamentos: list[AndamentoItem] = []
        vistos: set[str] = set()
        pagina = 1
        while pagina <= 30:
            url = (
                f"/Paginas/Modulos/Andamento/index.asp"
                f"?page={pagina}&cd_Causa={civ}&nu_Atendimento={nu_atd}&cd_Tipo_Atendimento=PRO&id_Servico={id_servico}&Permissao=0"
            )
            html = self._fetch_html_exyon(url)
            self._salvar_debug(civ, f"05_andamentos_p{pagina}", html)
            res = self.page.evaluate(
                """(html) => {
                    const doc = new DOMParser().parseFromString(html, 'text/html');
                    const out = [];
                    for (const tr of doc.querySelectorAll('tr')) {
                        const tds = Array.from(tr.children).filter(el => el.tagName === 'TD');
                        if (tds.length < 5) continue;
                        const numero = (tds[0].textContent || '').trim();
                        if (!/^\\d{5,}$/.test(numero)) continue;
                        const datasTxt = (tds[1].textContent || '').trim();
                        const fase = (tds[2].textContent || '').replace(/\\s+/g, ' ').trim();
                        const resumo = (tds[3].textContent || '').trim();
                        const docsTxt = (tds[4].textContent || '').trim();
                        const extrairData = (rotulo) => {
                            const re = new RegExp(rotulo + '\\\\s*:?\\\\s*(\\\\d{2}/\\\\d{2}/\\\\d{4}(?:\\\\s+\\\\d{2}:\\\\d{2})?)', 'i');
                            const m = datasTxt.match(re);
                            return m ? m[1].trim() : '';
                        };
                        const mDocs = docsTxt.match(/\\((\\d+)\\)/);
                        const primeiraLinha = (resumo.split('\\n').map(l => l.trim()).find(Boolean) || '').toUpperCase();
                        const tipo_registro = primeiraLinha.includes('WORKFLOW') ? 'WORKFLOW' : 'ANDAMENTO';
                        const mResp = resumo.match(/Respons[áa]vel\\s*:\\s*([^\\n]+)/i);
                        out.push({
                            numero,
                            data_andamento: extrairData('Andamento'),
                            data_prazo: extrairData('Prazo'),
                            data_cadastro: extrairData('Cadastro'),
                            fase,
                            resumo,
                            tipo_registro,
                            responsavel: mResp ? mResp[1].trim() : '',
                            qtd_docs: mDocs ? parseInt(mDocs[1], 10) : 0,
                        });
                    }
                    const pageNums = Array.from(doc.querySelectorAll('a')).map(a => a.textContent.trim());
                    return { out, pageNums };
                }""",
                html,
            )
            novos = 0
            for r in res["out"]:
                if r["numero"] in vistos:
                    continue
                vistos.add(r["numero"])
                andamentos.append(AndamentoItem(pagina=pagina, **r))
                novos += 1
            if novos == 0 or str(pagina + 1) not in res["pageNums"]:
                break
            pagina += 1
        return andamentos

    def _coletar_mensagens_http(self, civ: str, nu_atd: str) -> list[MensagemItem]:
        """Coleta todas as mensagens diretamente via Mensagem.asp?Tp_Msg=T (~200ms, sem abrir aba)."""
        url = (
            f"/Paginas/Prontuario_Juridico/Gerencia_Atendimento/Consulta_Atendimento/"
            f"Frame_Detalhe/Mensagens/Mensagem.asp"
            f"?cd_Causa={civ}&nu_Atendimento={nu_atd}&cd_Tipo_Atendimento=PRO&Tp_Msg=T"
        )
        html = self._fetch_html_exyon(url)
        if not html or ("404" in html[:300] and "<tr" not in html.lower()):
            raise ValueError("Mensagem.asp não retornou HTML válido")
        self._salvar_debug(civ, "04_mensagens_http", html)

        rows = self.page.evaluate(
            """(html) => {
                const doc = new DOMParser().parseFromString(html, 'text/html');
                const out = [];
                for (const tr of doc.querySelectorAll('tr')) {
                    const tds = Array.from(tr.children).filter(el => el.tagName === 'TD');
                    if (tds.length < 4) continue;
                    const data = (tds[0].textContent || '').trim();
                    if (!/^\\d{2}\\/\\d{2}\\/\\d{4}/.test(data)) continue;
                    const assunto = (tds[1].textContent || '').replace(/\\s+/g, ' ').trim();
                    const de = (tds[2].textContent || '').replace(/\\s+/g, ' ').trim();
                    const para = (tds[3].textContent || '').replace(/\\s+/g, ' ').trim();
                    const docTxt = tds[4] ? (tds[4].textContent || '').trim() : '';
                    const mDoc = docTxt.match(/\\((\\d+)\\)/);
                    const qtd_docs = mDoc ? parseInt(mDoc[1], 10) : 0;
                    const trHtml = tr.innerHTML || '';
                    const aberta = /color\\s*[:=]\\s*['"]?(red|#ff0000|#c00|rgb\\(\\s*255\\s*,\\s*0\\s*,\\s*0\\s*\\))/i.test(trHtml)
                        || /class\\s*=\\s*['"][^'"]*vermelh[^'"]*['"]/i.test(trHtml);
                    const corpo = (tr.getAttribute('data-dsmsg') || '').replace(/\\r\\n/g, '\\n').trim().slice(0, 4000);
                    out.push({ data, assunto, de, para, aberta, qtd_docs, corpo });
                }
                return out;
            }""",
            html,
        )
        return [MensagemItem(**r) for r in rows]

    def _coletar_documentos_http(self, civ: str, cpf: str) -> list[DocumentoCausaItem]:
        candidatas = [
            f"/popup/documento_causa_list_pop.asp?url=documento_causa_list_pop.asp&cd_Causa={civ}&cpf={cpf}&",
            f"/Paginas/Prontuario_Juridico/Gerencia_Atendimento/Consulta_Atendimento/Frame_Novo_Processo/documento_causa_list_pop.asp?cd_Causa={civ}&cpf={cpf}",
            f"/Paginas/Modulos/Documento/documento_causa_list_pop.asp?cd_Causa={civ}&cpf={cpf}",
        ]
        html = ""
        for url in candidatas:
            tent = self._fetch_html_exyon(url)
            if tent and "<tr" in tent.lower() and "404" not in tent[:300] and "não encontrada" not in tent[:500].lower():
                html = tent
                break
        if not html:
            raise ValueError("Nenhuma URL direta de documentos retornou tabela válida")
        self._salvar_debug(civ, "06_documentos_causa", html)
        rows = self.page.evaluate(
            """(html) => {
                const doc = new DOMParser().parseFromString(html, 'text/html');
                const out = [];
                for (const tr of doc.querySelectorAll('tr')) {
                    const tds = Array.from(tr.children).filter(el => el.tagName === 'TD');
                    if (tds.length < 2) continue;
                    const textos = tds.map(td => (td.textContent || '').replace(/\\s+/g, ' ').trim());
                    const combinado = textos.join(' ').trim();
                    if (!combinado || combinado.length < 3) continue;
                    if (/^(tipo|documento|descri[çc][ãa]o|data)/i.test(textos[0])) continue;
                    const origem = textos[2] || textos[1] || '';
                    const arquivo = textos.find(t => /\\.(pdf|docx?|xlsx?|png|jpe?g|txt|zip)$/i.test(t)) || '';
                    const tipo = textos[4] || textos[0] || '';
                    const data = textos.find(t => /^\\d{2}\\/\\d{2}\\/\\d{4}/.test(t)) || '';
                    const responsavel = textos[textos.length - 1] || '';
                    out.push({
                        nome: combinado,
                        tipo: tipo,
                        data: data,
                        observacao: textos.slice(1).join(' | '),
                        origem: origem,
                        arquivo: arquivo,
                        responsavel: responsavel,
                    });
                }
                return out;
            }""",
            html,
        )
        return [DocumentoCausaItem(**r) for r in rows]

    def coletar_status(self, civ: str) -> StatusProcessoInfo:
        fra = self._selecionar_ficha("STTTxt", "encerramento_servico.asp")
        self._salvar_debug(civ, "01_status", fra.content())

        dados = fra.evaluate(
            """() => {
                const texto = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim();
                const campos = {};
                for (const sel of document.querySelectorAll('select')) {
                    const key = sel.name || sel.id || 'select';
                    campos[key] = sel.options[sel.selectedIndex]?.text?.trim() || '';
                }
                for (const inp of document.querySelectorAll('input[type=text], input[readonly]')) {
                    const key = inp.name || inp.id || 'input';
                    if (inp.value) campos[key] = inp.value.trim();
                }
                return { texto, campos };
            }"""
        )

        campos = dados["campos"]
        cmb_status = (campos.get("cmb_Status") or "").strip().upper()
        if cmb_status:
            ativo = cmb_status == "ATIVO"
            situacao_bruta = cmb_status
        else:
            texto_upper = dados["texto"].upper()
            ativo = "ATIVO" in texto_upper
            situacao_bruta = "ATIVO" if ativo else "ENCERRADO"

        return StatusProcessoInfo(situacao_bruta=situacao_bruta, ativo=ativo, detalhes=campos)

    def coletar_financeiro(self, civ: str) -> list[LancamentoFinanceiro]:
        fra = self._selecionar_ficha("FINTxt", "Lancto_Financeiro.asp")
        lancamentos: list[LancamentoFinanceiro] = []
        codigos_vistos: set[str] = set()
        pagina_atual = 1

        while True:
            self._salvar_debug(civ, f"02_financeiro_p{pagina_atual}", fra.content())
            extraidos = fra.evaluate(
                """() => {
                    const results = [];
                    const tables = Array.from(document.querySelectorAll('table'));
                    // Cada lançamento no e-Xyon contém o rótulo "Cod Lancto:" e "Tipo de Lancto:"
                    for (const t of tables) {
                        const txt = t.innerText || '';
                        if (!txt.includes('Cod Lancto:') || !txt.includes('Tipo de Lancto:')) continue;
                        // Ignora tabelas pai que englobam múltiplos lançamentos
                        const codMatches = txt.match(/Cod Lancto:/g) || [];
                        if (codMatches.length > 1) continue;

                        const getVal = (label) => {
                            const cells = Array.from(t.querySelectorAll('td, th'));
                            for (let i = 0; i < cells.length; i++) {
                                const c = (cells[i].innerText || '').trim();
                                if (c === label || c.startsWith(label)) {
                                    const inline = c.slice(label.length).trim();
                                    if (inline) return inline;
                                    if (cells[i + 1]) return (cells[i + 1].innerText || '').trim();
                                }
                            }
                            return '';
                        };

                        // Tenta capturar status (ex: Finalizado) e contagem de anexos na linha pai
                        const parentRow = t.closest('tr');
                        const rowText = parentRow ? (parentRow.innerText || '') : txt;
                        let status = '';
                        const mStatus = rowText.match(/\\b(Finalizado|Cancelado|Pendente|Aprovado|Reprovado|Aguardando[^\\n]*)\\b/i);
                        if (mStatus) status = mStatus[1].trim();

                        let qtdDocs = 0;
                        const mDocs = rowText.match(/\\((\\d+)\\)/);
                        if (mDocs) qtdDocs = parseInt(mDocs[1], 10);

                        results.push({
                            cod_lancto: getVal('Cod Lancto:'),
                            tipo_lancto: getVal('Tipo de Lancto:'),
                            natureza_lancto: getVal('Natureza do Lancto:'),
                            forma_pagamento: getVal('Forma de Pagamento:'),
                            estorno: getVal('Estorno:'),
                            data_pagamento: getVal('Data de Pagamento:'),
                            valor: getVal('Valor:'),
                            justificativa: getVal('Justificativa:'),
                            status,
                            qtd_docs: qtdDocs
                        });
                    }
                    return results;
                }"""
            )

            novos = 0
            for item in extraidos:
                cod = item.get("cod_lancto") or ""
                if cod and cod in codigos_vistos:
                    continue
                if cod:
                    codigos_vistos.add(cod)
                lancamentos.append(LancamentoFinanceiro(pagina=pagina_atual, **item))
                novos += 1

            # Se a página não trouxe nenhum código novo, encerra a paginação
            if pagina_atual > 1 and novos == 0:
                break

            proxima = pagina_atual + 1
            avancou = fra.evaluate(
                """(nextPage) => {
                    const links = Array.from(document.querySelectorAll('a'));
                    const alvo = links.find(a => a.innerText.trim() === String(nextPage));
                    if (alvo) { alvo.click(); return true; }
                    return false;
                }""",
                proxima,
            )
            if not avancou:
                break
            time.sleep(0.8)
            fra.wait_for_load_state("domcontentloaded")
            pagina_atual = proxima

        return lancamentos

    def coletar_workflows(self, civ: str) -> list[ItemWorkflow]:
        def _extrair_linhas_visiveis(frame) -> tuple[list[dict[str, Any]], int]:
            return frame.evaluate(
                """() => {
                    const items = [];
                    const trs = Array.from(document.querySelectorAll('tr.jqgrow'));
                    const cell = (tr, suffix) => {
                        const td = tr.querySelector(`td[aria-describedby$="${suffix}"]`);
                        if (!td) return '';
                        return (td.innerText || td.getAttribute('title') || '').replace(/\\u00a0/g, ' ').trim();
                    };
                    for (const tr of trs) {
                        const rn = cell(tr, '_rn');
                        const wfId = cell(tr, '_id_Andamento') || cell(tr, '_id');
                        if (!wfId) continue;
                        items.push({
                            row_index: /^\\d+$/.test(rn) ? parseInt(rn, 10) : items.length + 1,
                            workflow_id: wfId,
                            workflow: cell(tr, '_nm_Workflow'),
                            fluxo: cell(tr, '_nm_Curso'),
                            seq: cell(tr, '_id_Seq'),
                            tarefa: cell(tr, '_nm_Tarefa'),
                            status: cell(tr, '_ds_Status') || cell(tr, '_status'),
                            inicio_prev: cell(tr, '_dt_Inicio_Prev2') || cell(tr, '_dt_Inicio_Prev1'),
                            termino_prev: cell(tr, '_dt_Termino_Prev2') || cell(tr, '_dt_Termino_Prev1'),
                            inicio_real: cell(tr, '_dt_Inicio_Real'),
                            termino_real: cell(tr, '_dt_Termino_Real'),
                            dias_sla: cell(tr, '_nu_Dias_SLA'),
                            dias_atraso: cell(tr, '_nu_Dias_Atraso'),
                            status_integracao: cell(tr, '_ds_Status_Integracao'),
                            grupo: cell(tr, '_nm_Grupo'),
                        });
                    }
                    let totalRecords = items.length;
                    try {
                        if (window.jQuery && window.jQuery('#grdWorkflow').length) {
                            const r = parseInt(window.jQuery('#grdWorkflow').jqGrid('getGridParam', 'records'), 10);
                            if (r > totalRecords) totalRecords = r;
                        }
                    } catch (e) {}
                    const infoEl = document.querySelector('.ui-paging-info');
                    if (infoEl) {
                        const m = (infoEl.textContent || '').match(/de\\s+(\\d+)/i);
                        if (m) {
                            const r = parseInt(m[1], 10);
                            if (r > totalRecords) totalRecords = r;
                        }
                    }
                    return [items, totalRecords];
                }"""
            )

        def _aguardar_grid_pronto(frame, timeout_s: float = 20.0) -> str:
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                try:
                    estado = frame.evaluate(
                        """() => {
                            if (!document.body) return 'wait';
                            const txt = document.body.innerText || '';
                            if (/Chave da acesso inv|Login\\.Logar|Acesso ao usu/i.test(txt)) return 'auth_err';
                            const loading = document.querySelector('.loading, #load_grdWorkflow, #load_grid');
                            const loadingVisivel = loading && window.getComputedStyle(loading).display !== 'none';
                            if (loadingVisivel) return 'wait';
                            const jqRows = document.querySelectorAll('tr.jqgrow');
                            if (jqRows.length > 0) return 'ok';
                            if (/Ver\\s+\\d+\\s*-\\s*\\d+\\s+de\\s+\\d+|Sem registros|Nenhum registro/i.test(txt)) return 'ok';
                            return 'wait';
                        }"""
                    )
                    if estado in ("ok", "auth_err"):
                        return estado
                except Exception:
                    pass
                time.sleep(0.35)
            return "timeout"

        fra = self._selecionar_ficha("WKFTxt", "viewFichaWorkflow.aspx", timeout_s=30.0)
        estado = _aguardar_grid_pronto(fra, timeout_s=20.0)
        if estado == "auth_err":
            logger.warning("[%s] Erro de chave no iframe de Workflow — tentando reabrir ficha WKF...", civ)
            time.sleep(1.2)
            fra = self._selecionar_ficha("WKFTxt", "viewFichaWorkflow.aspx", timeout_s=30.0)
            estado = _aguardar_grid_pronto(fra, timeout_s=20.0)
        if estado == "auth_err":
            raise RuntimeError(
                f"Erro de autenticação no iframe de Workflow em {civ} (Chave de acesso inválida). "
                "Item marcado para retentativa para evitar salvar 0 workflows."
            )

        rows, total_records = _extrair_linhas_visiveis(fra)
        acumulados: dict[str, dict[str, Any]] = {r["workflow_id"]: r for r in rows}

        # Se o jqGrid tiver mais de 20 registros (scroll virtual / paginação), carrega TODOS!
        if total_records > len(acumulados):
            logger.info("[%s] Workflow paginado (%d/%d carregados) — buscando todos os registros...", civ, len(acumulados), total_records)
            # Tentativa 1: recarregar jqGrid com rowNum grande em uma única requisição AJAX
            try:
                fra.evaluate(
                    """(alvo) => {
                        if (window.jQuery && window.jQuery('#grdWorkflow').length) {
                            const g = window.jQuery('#grdWorkflow');
                            g.jqGrid('setGridParam', { rowNum: Math.max(alvo + 50, 500), page: 1, scroll: false });
                            g.trigger('reloadGrid');
                        }
                    }""",
                    total_records,
                )
                time.sleep(0.6)
                _aguardar_grid_pronto(fra, timeout_s=12.0)
                rows2, total_records2 = _extrair_linhas_visiveis(fra)
                total_records = max(total_records, total_records2)
                for r in rows2:
                    acumulados[r["workflow_id"]] = r
            except Exception as exc:
                logger.debug("[%s] Falha ao expandir rowNum do jqGrid (%s) — usando scroll.", civ, exc)

            # Tentativa 2 (fallback garantido): rola .ui-jqgrid-bdiv passo a passo até carregar todos
            sem_novos = 0
            tentativas_scroll = 0
            while len(acumulados) < total_records and sem_novos < 4 and tentativas_scroll < 40:
                tentativas_scroll += 1
                antes = len(acumulados)
                try:
                    fra.evaluate(
                        """() => {
                            const bdiv = document.querySelector('#gview_grdWorkflow .ui-jqgrid-bdiv, .ui-jqgrid-bdiv');
                            if (bdiv) {
                                bdiv.scrollTop = bdiv.scrollTop + Math.max(Math.floor(bdiv.clientHeight * 0.75), 250);
                            }
                        }"""
                    )
                except Exception:
                    break
                time.sleep(0.95)
                _aguardar_grid_pronto(fra, timeout_s=6.0)
                lote, _ = _extrair_linhas_visiveis(fra)
                for r in lote:
                    acumulados[r["workflow_id"]] = r
                if len(acumulados) == antes:
                    sem_novos += 1
                else:
                    sem_novos = 0

            logger.info("[%s] Workflows coletados após paginação completa: %d/%d", civ, len(acumulados), total_records)

        self._salvar_debug(civ, "03_workflow", fra.content())

        ordenados = sorted(acumulados.values(), key=lambda x: (x["row_index"], x["workflow_id"]))
        return [ItemWorkflow(**r) for r in ordenados]

    def coletar_mensagens(self, civ: str) -> list[MensagemItem]:
        fra = self._selecionar_ficha("MSGTxt", "Mensagem_Titulo.asp")

        # Seleciona "Todas" (optMsgTotas) para enxergar todas as mensagens da causa
        fra.evaluate(
            """() => {
                const radio = document.getElementById('optMsgTotas');
                if (radio && !radio.checked) {
                    radio.click();
                } else if (typeof Listar === 'function') {
                    Listar('T');
                }
            }"""
        )
        time.sleep(0.8)
        self._salvar_debug(civ, "04_mensagens", fra.content())

        # Mensagens podem ser renderizadas direto em fraVazio ou em um iframe filho
        alvos = [fra] + list(fra.child_frames)
        mensagens: list[MensagemItem] = []

        for f in alvos:
            try:
                rows = f.evaluate(
                    """() => {
                        const out = [];
                        const trs = Array.from(document.querySelectorAll('tr'));
                        for (const tr of trs) {
                            const tds = Array.from(tr.children).filter(el => el.tagName === 'TD');
                            if (tds.length < 4) continue;
                            const data = (tds[0].innerText || '').trim();
                            if (!/^\\d{2}\\/\\d{2}\\/\\d{4}/.test(data)) continue;

                            const assunto = (tds[1].innerText || '').trim();
                            const de = (tds[2].innerText || '').trim();
                            const para = (tds[3].innerText || '').trim();
                            const docTxt = tds[4] ? (tds[4].innerText || '').trim() : '';
                            const mDoc = docTxt.match(/\\((\\d+)\\)/);
                            const qtd_docs = mDoc ? parseInt(mDoc[1], 10) : 0;

                            // Detecta texto vermelho (mensagem aberta/pendente)
                            const sampleEl = tds[1].querySelector('font, span, a, b') || tds[1];
                            const style = window.getComputedStyle(sampleEl);
                            const color = style.color || '';
                            const mRgb = color.match(/rgb\\((\\d+),\\s*(\\d+),\\s*(\\d+)\\)/i);
                            let aberta = false;
                            if (mRgb) {
                                const r = parseInt(mRgb[1], 10);
                                const g = parseInt(mRgb[2], 10);
                                const b = parseInt(mRgb[3], 10);
                                aberta = (r > 160 && g < 80 && b < 80);
                            }
                            if (!aberta && /red|#ff0000|#c00/i.test(tr.innerHTML)) {
                                aberta = true;
                            }

                            out.push({ data, assunto, de, para, aberta, qtd_docs });
                        }
                        return out;
                    }"""
                )
                for r in rows:
                    mensagens.append(MensagemItem(**r))
            except Exception:
                continue

        # Coleta o texto do Painel de Leitura (#tb_leitura) apenas para mensagens JÁ LIDAS
        # de temas relevantes (nunca clica em mensagens abertas/não lidas para não alterar status de leitura).
        palavras_tema = (
            "FINANCEIR", "BLOQUEIO", "TRANSFER", "DESBLOQUEIO",
            "PAGAMENTO", "APOLICE", "APÓLICE", "SEGURO", "FALHA", "ENCERRAMENTO", "DEPOSITO", "DEPÓSITO"
        )
        lidas_lidas = 0
        for f in alvos:
            try:
                trs = f.locator("tr")
                total_trs = trs.count()
                for idx in range(total_trs):
                    if lidas_lidas >= 15:
                        break
                    tr = trs.nth(idx)
                    tds = tr.locator(":scope > td")
                    if tds.count() < 4:
                        continue
                    data_txt = (tds.nth(0).inner_text() or "").strip()
                    if not re.match(r"^\d{2}/\d{2}/\d{4}", data_txt):
                        continue
                    assunto_txt = (tds.nth(1).inner_text() or "").strip()
                    assunto_up = assunto_txt.upper()
                    if not any(p in assunto_up for p in palavras_tema):
                        continue
                    alvo_msg = next(
                        (m for m in mensagens if m.data == data_txt and m.assunto == assunto_txt and not m.corpo),
                        None,
                    )
                    if not alvo_msg or alvo_msg.aberta:
                        continue
                    tr.click()
                    time.sleep(0.35)
                    corpo = fra.evaluate(
                        """() => {
                            const tb = document.getElementById('tb_leitura');
                            if (!tb) return '';
                            return (tb.innerText || '').replace(/^Painel de Leitura:\\s*/i, '').trim();
                        }"""
                    )
                    if corpo:
                        alvo_msg.corpo = corpo[:2000]
                        lidas_lidas += 1
            except Exception:
                continue

        return mensagens

    def coletar_andamentos(self, civ: str) -> list[AndamentoItem]:
        fra = self._selecionar_ficha("ANDATxt", "Modulos/Andamento/index.asp")
        andamentos: list[AndamentoItem] = []
        pagina_atual = 1

        while True:
            self._salvar_debug(civ, f"05_andamentos_p{pagina_atual}", fra.content())
            rows = fra.evaluate(
                """() => {
                    const out = [];
                    const trs = Array.from(document.querySelectorAll('tr'));
                    for (const tr of trs) {
                        const tds = Array.from(tr.children).filter(el => el.tagName === 'TD');
                        if (tds.length < 5) continue;
                        const numero = (tds[0].innerText || '').trim();
                        if (!/^\\d{5,}$/.test(numero)) continue;

                        const datasTxt = (tds[1].innerText || '').trim();
                        const fase = (tds[2].innerText || '').replace(/\\s+/g, ' ').trim();
                        const resumo = (tds[3].innerText || '').trim();
                        const docsTxt = (tds[4].innerText || '').trim();

                        const extrairData = (rotulo) => {
                            const re = new RegExp(rotulo + '\\\\s*:?\\\\s*(\\\\d{2}/\\\\d{2}/\\\\d{4}(?:\\\\s+\\\\d{2}:\\\\d{2})?)', 'i');
                            const m = datasTxt.match(re);
                            return m ? m[1].trim() : '';
                        };

                        const mDocs = docsTxt.match(/\\((\\d+)\\)/);
                        const qtd_docs = mDocs ? parseInt(mDocs[1], 10) : 0;

                        const primeiraLinha = (resumo.split('\\n')[0] || '').trim().toUpperCase();
                        const tipo_registro = primeiraLinha.includes('WORKFLOW') ? 'WORKFLOW' : 'ANDAMENTO';
                        const mResp = resumo.match(/Respons[áa]vel\\s*:\\s*([^\\n]+)/i);
                        const responsavel = mResp ? mResp[1].trim() : '';

                        out.push({
                            numero,
                            data_andamento: extrairData('Andamento'),
                            data_prazo: extrairData('Prazo'),
                            data_cadastro: extrairData('Cadastro'),
                            fase,
                            resumo,
                            tipo_registro,
                            responsavel,
                            qtd_docs,
                        });
                    }
                    return out;
                }"""
            )

            for r in rows:
                andamentos.append(AndamentoItem(pagina=pagina_atual, **r))

            proxima = pagina_atual + 1
            avancou = fra.evaluate(
                """(nextPage) => {
                    const links = Array.from(document.querySelectorAll('a'));
                    const alvo = links.find(a => a.innerText.trim() === String(nextPage));
                    if (alvo) { alvo.click(); return true; }
                    return false;
                }""",
                proxima,
            )
            if not avancou:
                break
            time.sleep(0.8)
            fra.wait_for_load_state("domcontentloaded")
            pagina_atual = proxima

        return andamentos

    def coletar_documentos_causa(self, civ: str) -> list[DocumentoCausaItem]:
        """Abre o popup de documentos da causa (btnDocumento) e lista todos os anexos."""
        frame_novo = self._require_frame("Frame_Novo_Processo")

        with self.page.expect_popup(timeout=15_000) as popup_info:
            frame_novo.click("#btnDocumento")

        popup = popup_info.value
        try:
            popup.wait_for_load_state("domcontentloaded")
            time.sleep(0.8)
            self._salvar_debug(civ, "06_documentos_causa", popup.content())

            # O popup usa /popup/pop.asp?url=documento_causa_list_pop.asp... (pode ter iframe interno)
            frames = [popup.main_frame] + list(popup.frames)
            docs: list[DocumentoCausaItem] = []

            for f in frames:
                try:
                    rows = f.evaluate(
                        """() => {
                            const out = [];
                            const trs = Array.from(document.querySelectorAll('tr'));
                            for (const tr of trs) {
                                const tds = Array.from(tr.children).filter(el => el.tagName === 'TD');
                                if (tds.length < 2) continue;
                                const textos = tds.map(td => (td.innerText || '').replace(/\\s+/g, ' ').trim());
                                const combinado = textos.join(' ').trim();
                                if (!combinado || combinado.length < 3) continue;
                                // Ignora cabeçalhos comuns
                                if (/^(tipo|documento|descri[çc][ãa]o|data)/i.test(textos[0])) continue;
                                out.push({
                                    nome: combinado,
                                    tipo: textos[0] || '',
                                    data: textos.find(t => /^\\d{2}\\/\\d{2}\\/\\d{4}/.test(t)) || '',
                                    observacao: textos.slice(1).join(' | '),
                                });
                            }
                            return out;
                        }"""
                    )
                    for r in rows:
                        docs.append(DocumentoCausaItem(**r))
                except Exception:
                    continue

            return docs
        finally:
            try:
                popup.close()
            except Exception:
                pass
