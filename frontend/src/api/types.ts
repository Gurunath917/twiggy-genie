/**
 * Exact TypeScript mirrors of implemented FastAPI Pydantic schemas
 * (backend/app/schemas/auth.py, backend/app/schemas/profile.py, backend/app/models/enums.py).
 */

export type DietType = "veg" | "egg" | "jain" | "nonveg";

export type AllergenCode =
  | "dairy"
  | "egg"
  | "gluten"
  | "peanut"
  | "shellfish"
  | "soy"
  | "tree_nut";

export type DatasetCity =
  | "Bengaluru"
  | "Chennai"
  | "Delhi"
  | "Hyderabad"
  | "Mumbai"
  | "Pune";

export interface ProfileOut {
  diet: DietType;
  allergens: AllergenCode[];
  city: DatasetCity;
  budget: number | null;
  lat: number | null;
  lng: number | null;
}

export interface UserOut {
  id: string;
  username: string;
  profile: ProfileOut;
}

export interface RegisterRequest {
  username: string;
  password: string;
  diet: DietType;
  allergens: AllergenCode[];
  city: DatasetCity;
  budget?: number | null;
  address_line?: string | null;
  lat?: number | null;
  lng?: number | null;
}

export interface RegisterResponse {
  user: UserOut;
}

export interface LoginRequest {
  username: string;
  password: string;
}

export interface LoginResponse {
  token: string;
  token_type: "bearer";
  expires_in: number;
}

export interface ProfileUpdateRequest {
  diet?: DietType;
  allergens?: AllergenCode[];
  city?: DatasetCity;
  budget?: number | null;
  address_line?: string | null;
  lat?: number | null;
  lng?: number | null;
}

export interface ApiErrorEnvelope {
  error: {
    code: string;
    message: string;
    details?: Record<string, unknown>;
  };
}
