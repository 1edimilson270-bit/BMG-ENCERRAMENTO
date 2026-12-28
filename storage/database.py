from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

_CIV_PADRAO_RE = re.compile(r"(CIV\d+)", re.IGNORECASE)


def normalizar_civ(raw: str) -> str:
    """Remove letras/sufixos indevidos no final do CIV (ex.: CIV1433039B -> CIV1433039)."""
    s = (raw or "").strip().upper()
    m = _CIV_PADRAO_RE.search(s)
    return m.group(1) if m else s


class BmgDatabase:
    """Persistência SQLite (modo WAL) para causas avaliadas e fila de importação."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._fila_lock = threading.Lock()
        self._inicializar()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _inicializar(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS causas (
                    civ TEXT PRIMARY KEY,
                    parte_contraria TEXT DEFAULT '',
                    parte_pro TEXT DEFAULT '',
                    id_servico TEXT DEFAULT '',
                    status_final TEXT DEFAULT '',
                    tipo_fluxo TEXT DEFAULT '',
                    desfecho TEXT DEFAULT 'OUTRO',
                    apto INTEGER DEFAULT 0,
                    qtd_pendencias INTEGER DEFAULT 0,
                    resumo TEXT DEFAULT '',
                    coletado_em TEXT DEFAULT '',
                    avaliado_em TEXT DEFAULT '',
                    avaliacao_json TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    atualizado_em TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fila_importacao (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    civ TEXT NOT NULL,
                    houve_segundo_grau INTEGER DEFAULT 0,
                    exige_cancelamento_cartao INTEGER DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pendente',
                    erro TEXT DEFAULT '',
                    criado_em TEXT NOT NULL,
                    atualizado_em TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_fila_status ON fila_importacao(status);
                CREATE INDEX IF NOT EXISTS idx_causas_desfecho ON causas(desfecho);
                """
            )
            # Migrações leves e seguras para bancos já existentes
            cols_fila = {r["name"] for r in conn.execute("PRAGMA table_info(fila_importacao)").fetchall()}
            if "reverificacao" not in cols_fila:
                conn.execute("ALTER TABLE fila_importacao ADD COLUMN reverificacao INTEGER DEFAULT 0")
            if "carteira" not in cols_fila:
                conn.execute("ALTER TABLE fila_importacao ADD COLUMN carteira TEXT DEFAULT 'ENCERRAMENTO'")

            cols_causas = {r["name"] for r in conn.execute("PRAGMA table_info(causas)").fetchall()}
            if "gargalo" not in cols_causas:
                conn.execute("ALTER TABLE causas ADD COLUMN gargalo TEXT DEFAULT ''")
            if "dias_parado" not in cols_causas:
                conn.execute("ALTER TABLE causas ADD COLUMN dias_parado INTEGER DEFAULT 0")
            if "carteiras" not in cols_causas:
                conn.execute("ALTER TABLE causas ADD COLUMN carteiras TEXT DEFAULT 'ENCERRAMENTO'")

    @staticmethod
    def _mesclar_carteiras(existente: str | None, nova: str | None) -> str:
        tags = [t.strip().upper() for t in (existente or "").split(",") if t.strip()]
        if nova:
            for t in nova.split(","):
                t_up = t.strip().upper()
                if t_up and t_up not in tags:
                    tags.append(t_up)
        if not tags:
            tags = ["ENCERRAMENTO"]
        return ",".join(tags)

    # =========================================================================
    # CAUSAS AVALIADAS
    # =========================================================================
    def salvar_causa(
        self,
        avaliacao: dict[str, Any],
        snapshot: dict[str, Any],
        desfecho: str,
        gargalo: str = "",
        dias_parado: int = 0,
        carteira: str | None = None,
    ) -> None:
        civ = normalizar_civ(avaliacao.get("civ") or snapshot.get("civ") or "")
        if not civ:
            return
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            row_prev = conn.execute("SELECT carteiras FROM causas WHERE civ = ?", (civ,)).fetchone()
            carteiras_str = self._mesclar_carteiras(row_prev["carteiras"] if row_prev else "", carteira)
            conn.execute(
                """
                INSERT INTO causas (
                    civ, parte_contraria, parte_pro, id_servico,
                    status_final, tipo_fluxo, desfecho, gargalo, dias_parado, carteiras, apto,
                    qtd_pendencias, resumo, coletado_em, avaliado_em,
                    avaliacao_json, snapshot_json, atualizado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(civ) DO UPDATE SET
                    parte_contraria=excluded.parte_contraria,
                    parte_pro=excluded.parte_pro,
                    id_servico=excluded.id_servico,
                    status_final=excluded.status_final,
                    tipo_fluxo=excluded.tipo_fluxo,
                    desfecho=excluded.desfecho,
                    gargalo=excluded.gargalo,
                    dias_parado=excluded.dias_parado,
                    carteiras=excluded.carteiras,
                    apto=excluded.apto,
                    qtd_pendencias=excluded.qtd_pendencias,
                    resumo=excluded.resumo,
                    coletado_em=excluded.coletado_em,
                    avaliado_em=excluded.avaliado_em,
                    avaliacao_json=excluded.avaliacao_json,
                    snapshot_json=excluded.snapshot_json,
                    atualizado_em=excluded.atualizado_em
                """,
                (
                    civ,
                    snapshot.get("parte_contraria", ""),
                    snapshot.get("parte_pro", ""),
                    snapshot.get("id_servico", ""),
                    avaliacao.get("status_final", ""),
                    avaliacao.get("tipo_fluxo", ""),
                    desfecho,
                    gargalo,
                    dias_parado,
                    carteiras_str,
                    1 if avaliacao.get("apto") else 0,
                    len(avaliacao.get("pendencias") or []),
                    avaliacao.get("resumo", ""),
                    snapshot.get("coletado_em", ""),
                    avaliacao.get("avaliado_em", ""),
                    json.dumps(avaliacao, ensure_ascii=False),
                    json.dumps(snapshot, ensure_ascii=False),
                    agora,
                ),
            )

    def listar_causas(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT civ, parte_contraria, parte_pro, status_final, tipo_fluxo,
                       desfecho, gargalo, dias_parado, COALESCE(carteiras, 'ENCERRAMENTO') AS carteiras,
                       apto, qtd_pendencias, resumo,
                       coletado_em, avaliado_em, atualizado_em
                FROM causas
                ORDER BY atualizado_em DESC
                """
            ).fetchall()
        return [
            {
                "civ": r["civ"],
                "parte_contraria": r["parte_contraria"],
                "parte_pro": r["parte_pro"],
                "status_final": r["status_final"],
                "tipo_fluxo": r["tipo_fluxo"],
                "desfecho": r["desfecho"],
                "gargalo": r["gargalo"] or "",
                "dias_parado": r["dias_parado"] or 0,
                "carteiras": [t.strip().upper() for t in (r["carteiras"] or "ENCERRAMENTO").split(",") if t.strip()],
                "apto": bool(r["apto"]),
                "qtd_pendencias": r["qtd_pendencias"],
                "resumo": r["resumo"],
                "coletado_em": r["coletado_em"],
                "avaliado_em": r["avaliado_em"],
                "atualizado_em": r["atualizado_em"],
            }
            for r in rows
        ]

    def obter_causa(self, civ: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT avaliacao_json, snapshot_json FROM causas WHERE civ = ?",
                (civ.strip().upper(),),
            ).fetchone()
        if not row:
            return None
        return {
            "avaliacao": json.loads(row["avaliacao_json"]),
            "snapshot": json.loads(row["snapshot_json"]),
        }

    def migrar_jsons_existentes(self, output_dir: Path, classificar_desfecho_fn) -> int:
        """Importa automaticamente JSONs de output/ que ainda não estão no SQLite."""
        if not output_dir.exists():
            return 0
        existentes = {c["civ"] for c in self.listar_causas()}
        migrados = 0
        for arq in sorted(output_dir.glob("*_encerramento.json"), key=lambda p: p.stat().st_mtime):
            try:
                data = json.loads(arq.read_text(encoding="utf-8"))
                av = data["avaliacao"]
                sn = data["snapshot"]
                civ = (av.get("civ") or sn.get("civ") or "").strip().upper()
                if not civ or civ in existentes:
                    continue
                desf = classificar_desfecho_fn(sn, av.get("tipo_fluxo", ""))
                self.salvar_causa(av, sn, desf)
                existentes.add(civ)
                migrados += 1
            except Exception:
                continue
        return migrados

    # =========================================================================
    # FILA DE IMPORTAÇÃO
    # =========================================================================
    def adicionar_fila(
        self,
        civs: list[str],
        houve_segundo_grau: bool = False,
        exige_cancelamento_cartao: bool = False,
        carteira: str = "ENCERRAMENTO",
    ) -> list[dict[str, Any]]:
        """
        Enfileira CIVs sem duplicar e vincula a tag de carteira (ex.: ENCERRAMENTO, BLOQUEIO, OBF, PAGAMENTO):
        - Se o CIV já está na tabela 'causas', marca reverificacao = 1 e já adiciona a carteira em causas.carteiras.
        - Se o CIV já tem linha em 'fila_importacao', atualiza a própria linha para 'pendente'.
        """
        agora = datetime.now().isoformat(timespec="seconds")
        carteira_norm = (carteira or "ENCERRAMENTO").strip().upper() or "ENCERRAMENTO"
        adicionados = []
        vistos: set[str] = set()
        with self._connect() as conn:
            ja_cadastrados = {
                r["civ"]: r["carteiras"]
                for r in conn.execute("SELECT civ, COALESCE(carteiras, 'ENCERRAMENTO') AS carteiras FROM causas").fetchall()
            }
            fila_existente = {
                r["civ"]: (r["id"], r["status"])
                for r in conn.execute("SELECT id, civ, status FROM fila_importacao ORDER BY id DESC").fetchall()
            }
            for raw in civs:
                civ = normalizar_civ(raw)
                if not civ or civ in vistos:
                    continue
                vistos.add(civ)
                eh_reverif = 1 if civ in ja_cadastrados else 0

                if civ in ja_cadastrados:
                    nova_c = self._mesclar_carteiras(ja_cadastrados[civ], carteira_norm)
                    if nova_c != ja_cadastrados[civ]:
                        conn.execute("UPDATE causas SET carteiras = ? WHERE civ = ?", (nova_c, civ))
                        ja_cadastrados[civ] = nova_c

                if civ in fila_existente:
                    item_id, st_atual = fila_existente[civ]
                    if st_atual in ("pendente", "processando"):
                        continue
                    conn.execute(
                        """
                        UPDATE fila_importacao
                        SET status = 'pendente',
                            erro = '',
                            houve_segundo_grau = ?,
                            exige_cancelamento_cartao = ?,
                            reverificacao = ?,
                            carteira = ?,
                            atualizado_em = ?
                        WHERE id = ?
                        """,
                        (
                            1 if houve_segundo_grau else 0,
                            1 if exige_cancelamento_cartao else 0,
                            eh_reverif,
                            carteira_norm,
                            agora,
                            item_id,
                        ),
                    )
                    adicionados.append({"id": item_id, "civ": civ, "reverificacao": bool(eh_reverif), "carteira": carteira_norm})
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO fila_importacao (
                            civ, houve_segundo_grau, exige_cancelamento_cartao,
                            status, erro, reverificacao, carteira, criado_em, atualizado_em
                        ) VALUES (?, ?, ?, 'pendente', '', ?, ?, ?, ?)
                        """,
                        (
                            civ,
                            1 if houve_segundo_grau else 0,
                            1 if exige_cancelamento_cartao else 0,
                            eh_reverif,
                            carteira_norm,
                            agora,
                            agora,
                        ),
                    )
                    adicionados.append({"id": cur.lastrowid, "civ": civ, "reverificacao": bool(eh_reverif), "carteira": carteira_norm})
        return adicionados

    def listar_fila(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, civ, houve_segundo_grau, exige_cancelamento_cartao,
                       status, erro, COALESCE(reverificacao, 0) AS reverificacao,
                       COALESCE(carteira, 'ENCERRAMENTO') AS carteira,
                       criado_em, atualizado_em
                FROM fila_importacao
                ORDER BY
                    CASE status
                        WHEN 'processando' THEN 0
                        WHEN 'pendente' THEN 1
                        WHEN 'erro' THEN 2
                        ELSE 3
                    END,
                    id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def obter_pendentes(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, civ, houve_segundo_grau, exige_cancelamento_cartao,
                       COALESCE(carteira, 'ENCERRAMENTO') AS carteira
                FROM fila_importacao
                WHERE status = 'pendente'
                ORDER BY id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def reservar_proximo_pendente(self) -> dict[str, Any] | None:
        """
        Reserva atomicamente o próximo item 'pendente' e marca como 'processando'.
        Seguro para múltiplos workers/abas paralelas (nunca entrega o mesmo CIV a dois painéis).
        """
        agora = datetime.now().isoformat(timespec="seconds")
        with self._fila_lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT id, civ, houve_segundo_grau, exige_cancelamento_cartao,
                           COALESCE(carteira, 'ENCERRAMENTO') AS carteira
                    FROM fila_importacao
                    WHERE status = 'pendente'
                    ORDER BY id ASC
                    LIMIT 1
                    """
                ).fetchone()
                if not row:
                    return None
                conn.execute(
                    "UPDATE fila_importacao SET status = 'processando', atualizado_em = ? WHERE id = ?",
                    (agora, row["id"]),
                )
                return dict(row)

    def reverter_processando_para_pendente(self) -> int:
        """Recupera itens que ficaram presos em 'processando' após reinício do servidor."""
        agora = datetime.now().isoformat(timespec="seconds")
        with self._fila_lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "UPDATE fila_importacao SET status = 'pendente', atualizado_em = ? WHERE status = 'processando'",
                    (agora,),
                )
                return cur.rowcount

    def atualizar_status_fila(self, item_id: int, status: str, erro: str = "") -> None:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "UPDATE fila_importacao SET status = ?, erro = ?, atualizado_em = ? WHERE id = ?",
                (status, erro[:500], agora, item_id),
            )

    def resumo_fila(self) -> dict[str, int]:
        resumo = {"pendente": 0, "processando": 0, "concluido": 0, "erro": 0, "total": 0}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS qtd FROM fila_importacao GROUP BY status"
            ).fetchall()
        for r in rows:
            st = r["status"]
            qtd = int(r["qtd"] or 0)
            resumo[st] = qtd
            resumo["total"] += qtd
        return resumo

    def abortar_fila(self) -> int:
        """Remove todos os itens pendentes/em processamento da fila, preservando concluídos e a base de causas."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM fila_importacao WHERE status IN ('pendente', 'processando')")
            return cur.rowcount

    def limpar_concluidos_fila(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM fila_importacao WHERE status IN ('concluido', 'erro')")
            return cur.rowcount

    def reenviar_erros_fila(self) -> int:
        agora = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE fila_importacao SET status = 'pendente', erro = '', atualizado_em = ? WHERE status = 'erro'",
                (agora,),
            )
            return cur.rowcount
