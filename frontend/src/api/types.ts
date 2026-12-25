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

/**
 * Exact TypeScript mirrors of backend/app/schemas/restaurant.py
 * and backend/app/schemas/menu.py.
 */

export type CuisineType =
  | "Biryani"
  | "Chinese"
  | "Desserts"
  | "Healthy"
  | "North Indian"
  | "Seafood"
  | "South Indian"
  | "Street Food";

export type EtaSource = "user_coordinates" | "city_centroid";

export type VegType = "veg" | "egg" | "nonveg";

export interface RestaurantOut {
  id: string;
  name: string;
  city: string;
  cuisine: string;
  rating: number;
  price_band: number;
  is_open: boolean;
  open_hours: string;
  eta_minutes: number;
  eta_source: EtaSource;
  eta_is_estimated: boolean;
  description: string;
}

export interface RestaurantListResponse {
  restaurants: RestaurantOut[];
}

export interface RestaurantDetailOut extends RestaurantOut {
  menu_url: string;
}

export interface MenuRestaurantOut {
  id: string;
  name: string;
  is_open: boolean;
}

export interface DishOut {
  id: string;
  name: string;
  veg_type: VegType;
  jain_friendly: boolean;
  spice_level: number;
  allergens: string[];
  price: number;
  prep_minutes: number;
  rating: number;
}

export interface MenuResponse {
  restaurant: MenuRestaurantOut;
  dishes: DishOut[];
}

export interface RestaurantQueryParams {
  city?: DatasetCity | string;
  cuisine?: CuisineType | string;
  name_query?: string;
  open_only?: boolean;
  veg_safe?: boolean;
  max_price_band?: number;
}

export interface MenuQueryParams {
  veg_only?: boolean;
  jain_friendly?: boolean;
  max_price?: number;
  spice_min?: number;
  spice_max?: number;
  exclude_allergens?: AllergenCode[];
}

/**
 * Exact TypeScript mirrors of backend/app/schemas/cart.py
 * and backend/app/schemas/order.py.
 */

export interface CartRestaurantOut {
  id: string;
  name: string;
  is_open: boolean;
}

export interface CartViolationOut {
  code: string;
  message: string;
  details: Record<string, unknown>;
}

export interface CartItemOut {
  dish_id: string;
  name: string;
  quantity: number;
  unit_price: number;
  veg_type: VegType;
  allergens: string[];
  violations: CartViolationOut[];
}

export interface CartWarningOut {
  code: string;
  message: string;
}

export interface CartResponse {
  restaurant: CartRestaurantOut | null;
  items: CartItemOut[];
  subtotal: number;
  warnings: CartWarningOut[];
  version: number;
}

export interface CartItemAddRequest {
  dish_id: string;
  quantity?: number;
  budget?: number | null;
  confirm_switch?: boolean;
}

export interface CartItemUpdateRequest {
  quantity: number;
}

export type OrderStatus =
  | "PLACED"
  | "ACCEPTED"
  | "PREPARING"
  | "OUT_FOR_DELIVERY"
  | "DELIVERED"
  | "CANCELLED";

export interface OrderPreviewRequest {
  budget?: number | null;
}

export interface OrderPreviewRestaurantOut {
  id: string;
  name: string;
}

export interface OrderPreviewItemOut {
  dish_id: string;
  name: string;
  quantity: number;
  unit_price: number;
}

export interface OrderPreviewResponse {
  confirmation_id: string;
  order_fingerprint: string;
  consent_url: string;
  expires_at: string;
  expires_in_seconds: number;
  restaurant: OrderPreviewRestaurantOut;
  items: OrderPreviewItemOut[];
  total_amount: number;
  eta_minutes: number;
  eta_source: EtaSource;
  eta_is_estimated: boolean;
  requires_second_confirmation: boolean;
  cart_version: number;
  warnings: CartWarningOut[];
}

export interface OrderConsentRequest {
  step: 1 | 2;
  order_fingerprint: string;
  total_amount: number;
}

export interface OrderConsentResponse {
  confirmation_id: string;
  step: number;
  consented: boolean;
  requires_second_confirmation: boolean;
  ready_to_place: boolean;
}

export interface OrderPlaceRequest {
  confirmation_id: string;
}

export interface OrderOut {
  id: string;
  status: OrderStatus;
  restaurant_id: string;
  total_amount: number;
  eta_minutes: number;
  eta_source: EtaSource;
  eta_is_estimated: boolean;
  placed_at: string;
}

export interface OrderPlaceResponse {
  order: OrderOut;
}

export interface OrderEventOut {
  from_status: OrderStatus | null;
  to_status: OrderStatus;
  occurred_at: string;
}

export interface OrderListResponse {
  orders: OrderOut[];
}

export interface OrderDetailResponse {
  order: OrderOut;
  events: OrderEventOut[];
}

export interface OrderCancelRequest {
  reason?: string | null;
}

export interface OrderCancelResponse {
  order: OrderOut;
}
