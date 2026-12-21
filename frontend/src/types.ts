export interface PropertyInput {
  locality: string;
  bhk: number;
  typology?: string;
  is_rk?: boolean;
  carpet_sqft: number;
  floor: number;
  total_floors: number;
  age_years: number;
  parking: string;
  facing: string;
  furnishing?: string;
  society_amenities?: string;
  lat?: number;
  lng?: number;
}

export interface ShapFactor {
  factor: string;
  impact_lakhs: number;
  direction: 'positive' | 'negative' | 'neutral';
  description: string;
}

export interface ComparableProperty {
  id: string;
  society: string;
  locality: string;
  sub_locality: string;
  bhk: number;
  carpet_sqft: number;
  builtup_sqft: number;
  floor: number;
  total_floors: number;
  age_years: number;
  parking: string;
  facing: string;
  lat: number;
  lng: number;
  price_lakhs: number;
  price_per_sqft_carpet: number;
  sale_date: string;
  verified_source: string;
  distance_km: number;
  similarity_score: number;
  adjusted_price_lakhs: number;
  adjustment_notes: string;
}

/** Statutory circle rate. Fields are null where no schedule is published. */
export interface GovernmentBenchmark {
  ready_reckoner_rate_carpet?: number | null;
  ready_reckoner_rate_builtup?: number | null;
  government_floor_value_lakhs?: number | null;
  market_premium_pct?: number | null;
  stamp_duty_pct?: number | null;
  stamp_duty_estimate_lakhs?: number | null;
  registration_charge_inr?: number | null;
  statutory_authority?: string | null;
  statutory_note?: string | null;
}

export interface SurroundingLocalityAnalysis {
  surrounding_rate_premium_per_sqft: number;
  nearest_transit: {
    name: string;
    distance_km: number;
  };
  nearest_employment_hub: {
    name: string;
    distance_km: number;
  };
  indices: {
    transit_accessibility: number;
    employment_proximity: number;
    walkability_score: number;
    civic_infrastructure: number;
  };
  amenities_count: {
    within_500m: number;
    within_1500m: number;
    within_3000m: number;
  };
  sample_surrounding_pois: Array<{
    name: string;
    type: string;
    distance_km: number;
  }>;
}

export interface GeminiAiLayer {
  /** Present when narrative generation is disabled; explains why. */
  available?: boolean;
  note?: string;
  source: string;
  livability_summary: string;
  infrastructure_catalysts: string[];
  rental_yield_outlook: string;
  appraisal_verdict: string;
}

/** Confidence tier attached to every valuation by the serving layer. */
export interface ValuationConfidence {
  tier: 'high' | 'moderate' | 'low' | 'insufficient' | string;
  label?: string;
  guidance?: string;
  reasons?: string[];
  locality_records?: number;
  fallback_depth?: number;
}

/** One stakeholder agent's own view of the property. */
export interface PanelAgentView {
  role: string;
  stance: string;
  value_lakhs: number | null;
  confidence: number;
  reasoning: string;
  abstained: boolean;
  abstain_reason?: string | null;
}

/** Negotiation range and pricing verdict from the multi-agent panel. */
export interface AgenticVerdictPayload {
  fair_value_lakhs: number | null;
  negotiation_range_lakhs: {
    low: number | null;
    high: number | null;
    buyer_walk_away: number | null;
    expected_clearing: number | null;
    seller_ask: number | null;
    max_financeable: number | null;
  };
  contestedness?: { score: number; interpretation: string };
  expected_days_on_market?: number | null;
  conflicts?: { type: string; severity: string; detail: string }[];
  panel?: PanelAgentView[];
  available?: boolean;
  error?: string;
}

export interface ValuationResult {
  confidence?: ValuationConfidence;
  agentic_verdict?: AgenticVerdictPayload;
  price_basis?: { basis: string; note: string };
  area_basis?: string;
  area_basis_note?: string;
  estimated_value_crores?: number;
  latency_ms?: number;
  estimated_value_lakhs: number;
  value_range_lakhs: {
    min: number;
    max: number;
    confidence_level: string;
  };
  rate_per_sqft_carpet: number;
  property_summary: {
    locality: string;
    district: string;
    region: string;
    authority: string;
    formatted_address: string;
    bhk: number;
    typology?: string;
    carpet_sqft: number;
    builtup_sqft_est: number;
    floor: number;
    total_floors: number;
    age_years: number;
    parking: string;
    lat: number;
    lng: number;
  };
  government_benchmark: GovernmentBenchmark;
  explainability_waterfall: {
    baseline_expected_lakhs: number;
    factors: ShapFactor[];
  };
  surrounding_locality_analysis: SurroundingLocalityAnalysis;
  geospatial_scores: {
    transit_score: number;
    employment_score: number;
    walkability_score: number;
    civic_score: number;
    nearest_metro_km: number;
    nearest_job_hub_km: number;
  };
  gemini_ai_layer: GeminiAiLayer;
  comparable_properties: ComparableProperty[];
}

export interface InfrastructureNode {
  name: string;
  category: string;
  lat: number;
  lng: number;
  impact_radius_km?: number;
}

export interface AppraisalMemorandum {
  memorandum_id: string;
  valuation_date: string;
  valuation_standard: string;
  executive_summary: string;
  statutory_analysis: string;
  infrastructure_highlights: string;
  comparable_reconciliation: string;
  risk_and_sensitivity_factors: string[];
  appraiser_note: string;
}

export interface ChatParseResponse {
  parsed_property: PropertyInput;
  valuation: ValuationResult;
  ai_reply: string;
}
