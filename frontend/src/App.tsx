import { BrowserRouter, Route, Routes } from "react-router-dom";
import { AppShell } from "./components/layout/AppShell";
import { ErrorBoundary } from "./components/layout/ErrorBoundary";
import { ProtectedRoute } from "./components/layout/ProtectedRoute";
import { BasketPage } from "./pages/BasketPage";
import { CheckoutConfirmPage } from "./pages/CheckoutConfirmPage";
import { GeniePage } from "./pages/GeniePage";
import { HomePage } from "./pages/HomePage";
import { LoginPage } from "./pages/LoginPage";
import { NotFoundPage } from "./pages/NotFoundPage";
import { OrderDetailPage } from "./pages/OrderDetailPage";
import { OrdersPage } from "./pages/OrdersPage";
import { PreferencesPage } from "./pages/PreferencesPage";
import { RegisterPage } from "./pages/RegisterPage";
import { RestaurantMenuPage } from "./pages/RestaurantMenuPage";
import { RestaurantsPage } from "./pages/RestaurantsPage";
import { AuthProvider } from "./state/AuthContext";
import { CartProvider } from "./state/CartContext";
import { GenieProvider } from "./state/GenieContext";
import { ToastProvider } from "./state/ToastContext";

export function AppRoutes() {
  return (
    <CartProvider>
      <GenieProvider>
        <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        <Route element={<AppShell />}>
          <Route index element={<HomePage />} />
          <Route
            path="/preferences"
            element={
              <ProtectedRoute>
                <PreferencesPage />
              </ProtectedRoute>
            }
          />
          <Route
            path="/restaurants"
            element={
              <ProtectedRoute>
                <RestaurantsPage />
              </ProtectedRoute>
            }
          />
          <Route
            path="/restaurants/:id"
            element={
              <ProtectedRoute>
                <RestaurantMenuPage />
              </ProtectedRoute>
            }
          />
          <Route
            path="/basket"
            element={
              <ProtectedRoute>
                <BasketPage />
              </ProtectedRoute>
            }
          />
          <Route
            path="/orders/confirm/:confirmationId"
            element={
              <ProtectedRoute>
                <CheckoutConfirmPage />
              </ProtectedRoute>
            }
          />
          <Route
            path="/orders"
            element={
              <ProtectedRoute>
                <OrdersPage />
              </ProtectedRoute>
            }
          />
          <Route
            path="/orders/:id"
            element={
              <ProtectedRoute>
                <OrderDetailPage />
              </ProtectedRoute>
            }
          />
          <Route
            path="/genie"
            element={
              <ProtectedRoute>
                <GeniePage />
              </ProtectedRoute>
            }
          />
          <Route path="*" element={<NotFoundPage />} />
        </Route>
      </Routes>
      </GenieProvider>
    </CartProvider>
  );
}

export function App() {
  return (
    <ErrorBoundary>
      <ToastProvider>
        <AuthProvider>
          <BrowserRouter>
            <AppRoutes />
          </BrowserRouter>
        </AuthProvider>
      </ToastProvider>
    </ErrorBoundary>
  );
}

export default App;
