package ua.pultpc.app;

import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.service.quicksettings.Tile;
import android.service.quicksettings.TileService;

/**
 * Кнопка «На ПК» у шторці (швидкі налаштування): скопіював посилання в YouTube — тиснеш її, і відео відкривається
 * на ПК, а ти лишаєшся в YouTube. Сама кнопка буфер обміну прочитати не може (Android дає це лише застосунку
 * на екрані), тож відкриває на мить невидимий ClipActivity.
 */
public class ToPcTile extends TileService {
    private static final String PREF_ADDED = "tile_added";

    @Override
    public void onStartListening() {
        setAdded(this, true); // шторку відкрито, а кнопка в ній є
        Tile tile = getQsTile();
        if (tile == null) {
            return;
        }
        tile.setState(Tile.STATE_INACTIVE);
        tile.setLabel(getString(R.string.tile_label));
        if (Build.VERSION.SDK_INT >= 29) {
            tile.setSubtitle(getString(R.string.tile_subtitle));
        }
        tile.updateTile();
    }

    @Override
    public void onTileAdded() {
        setAdded(this, true);
    }

    @Override
    public void onTileRemoved() {
        setAdded(this, false);
    }

    @Override
    public void onClick() {
        if (isLocked()) {
            unlockAndRun(this::launch); // на заблокованому телефоні спершу розблокувати
        } else {
            launch();
        }
    }

    @SuppressWarnings("deprecation")
    private void launch() {
        Intent intent = new Intent(this, ClipActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_NO_ANIMATION);
        if (Build.VERSION.SDK_INT >= 34) {
            startActivityAndCollapse(PendingIntent.getActivity(this, 0, intent,
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT));
        } else {
            startActivityAndCollapse(intent);
        }
    }

    static boolean isAdded(Context context) {
        return context.getSharedPreferences(MainActivity.PREFS, Context.MODE_PRIVATE).getBoolean(PREF_ADDED, false);
    }

    static void setAdded(Context context, boolean added) {
        if (isAdded(context) != added) {
            context.getSharedPreferences(MainActivity.PREFS, Context.MODE_PRIVATE).edit()
                    .putBoolean(PREF_ADDED, added).apply();
        }
    }
}
