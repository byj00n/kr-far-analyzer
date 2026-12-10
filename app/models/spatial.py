from datetime import datetime
from decimal import Decimal
from typing import Any

from geoalchemy2 import Geometry
from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class CadastralMap(Base):
    """1. 연속지적도 테이블 (EPSG:5179)."""

    __tablename__ = "cadastral_map"

    pnu: Mapped[str] = mapped_column(String(19), primary_key=True, comment="필지고유번호(19자리)")
    jibun: Mapped[str | None] = mapped_column(String(50), nullable=True, comment="지번")
    sido_cd: Mapped[str | None] = mapped_column(
        String(2), Computed("SUBSTRING(pnu, 1, 2)", persisted=True)
    )
    sigungu_cd: Mapped[str | None] = mapped_column(
        String(5), Computed("SUBSTRING(pnu, 1, 5)", persisted=True)
    )
    bjdong_cd: Mapped[str | None] = mapped_column(
        String(5), Computed("SUBSTRING(pnu, 6, 5)", persisted=True)
    )
    land_type: Mapped[str | None] = mapped_column(
        String(1), Computed("SUBSTRING(pnu, 11, 1)", persisted=True)
    )
    bonbun: Mapped[str | None] = mapped_column(
        String(4), Computed("SUBSTRING(pnu, 12, 4)", persisted=True)
    )
    bubun: Mapped[str | None] = mapped_column(
        String(4), Computed("SUBSTRING(pnu, 16, 4)", persisted=True)
    )
    jimok_cd: Mapped[str | None] = mapped_column(String(2), nullable=True)
    jimok_nm: Mapped[str | None] = mapped_column(String(20), nullable=True)
    land_area_m2: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    geom: Mapped[Any] = mapped_column(
        Geometry(geometry_type="MULTIPOLYGON", srid=5179, spatial_index=False),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("idx_cadastral_map_geom", "geom", postgresql_using="gist"),
        Index("idx_cadastral_map_sigungu", "sigungu_cd"),
        Index("idx_cadastral_map_bjdong", "bjdong_cd"),
    )


class ZoningDistrict(Base):
    """2. 용도지역지구 테이블 (EPSG:5179)."""

    __tablename__ = "zoning_district"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sido_cd: Mapped[str] = mapped_column(String(2), default="11")
    zoning_code: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    zoning_name: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[str | None] = mapped_column(String(50), nullable=True)
    geom: Mapped[Any] = mapped_column(
        Geometry(geometry_type="MULTIPOLYGON", srid=5179, spatial_index=False),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("idx_zoning_district_geom", "geom", postgresql_using="gist"),
    )


class BuildingRegisterSummary(Base):
    """3. 건축물대장 표제부 테이블."""

    __tablename__ = "building_register_summary"

    mgm_bldrgst_pk: Mapped[str] = mapped_column(String(40), primary_key=True)
    pnu: Mapped[str] = mapped_column(String(19), nullable=False, index=True)
    bld_nm: Mapped[str | None] = mapped_column(String(100), nullable=True)
    main_purps_cd: Mapped[str | None] = mapped_column(String(10), nullable=True)
    main_purps_cd_nm: Mapped[str | None] = mapped_column(String(100), nullable=True)
    strct_cd_nm: Mapped[str | None] = mapped_column(String(100), nullable=True)
    plat_area_m2: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    arch_area_m2: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    tot_area_m2: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    far_calc_area_m2: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), comment="용적률산정용연면적(m2)"
    )
    bc_rat: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    vl_rat: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    grnd_flr_cnt: Mapped[int] = mapped_column(Integer, default=0)
    ugrnd_flr_cnt: Mapped[int] = mapped_column(Integer, default=0)
    use_apr_day: Mapped[str | None] = mapped_column(String(8), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    floors: Mapped[list["BuildingFloor"]] = relationship(
        "BuildingFloor", back_populates="building", cascade="all, delete-orphan"
    )


class BuildingFloor(Base):
    """4. 건축물 층별개요 테이블."""

    __tablename__ = "building_floor"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mgm_bldrgst_pk: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("building_register_summary.mgm_bldrgst_pk", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    pnu: Mapped[str] = mapped_column(String(19), nullable=False, index=True)
    flr_gb_cd: Mapped[str | None] = mapped_column(String(10), nullable=True)
    flr_gb_cd_nm: Mapped[str | None] = mapped_column(String(50), nullable=True)
    flr_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    flr_area_m2: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    main_purps_cd: Mapped[str | None] = mapped_column(String(10), nullable=True)
    main_purps_cd_nm: Mapped[str | None] = mapped_column(String(100), nullable=True)
    is_far_excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    building: Mapped["BuildingRegisterSummary"] = relationship(
        "BuildingRegisterSummary", back_populates="floors"
    )


class FarLimitStandard(Base):
    """5. 지자체 조례 건폐율/용적률 기준표."""

    __tablename__ = "far_limit_standard"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sido_cd: Mapped[str] = mapped_column(String(2), nullable=False)
    zoning_code: Mapped[str] = mapped_column(String(10), nullable=False)
    zoning_name: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[str | None] = mapped_column(String(50), nullable=True)
    max_bcr: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    max_far: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    reference_law: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("sido_cd", "zoning_code", name="uq_sido_zoning"),
    )


class FarAnalysisResult(Base):
    """6. 필지별 용적률 및 잔여용량 분석 결과 테이블."""

    __tablename__ = "far_analysis_result"

    pnu: Mapped[str] = mapped_column(String(19), primary_key=True)
    sigungu_cd: Mapped[str | None] = mapped_column(String(5), nullable=True, index=True)
    land_area_m2: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    primary_zoning_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    primary_zoning_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    weighted_legal_far: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    current_arch_area_m2: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    current_far_calc_area_m2: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00")
    )
    current_bcr: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("0.00"))
    current_far: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("0.00"))
    max_legal_far_area_m2: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    capacity_gap_m2: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0.00"))
    building_count: Mapped[int] = mapped_column(Integer, default=0)
    oldest_use_apr_day: Mapped[str | None] = mapped_column(String(8), nullable=True)
    analyzed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
