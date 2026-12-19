# Plot one emissions series

Start in an empty project with Python 3.12 or later.
This tutorial reads public data and writes a PNG locally.

```bash
uv init --bare
uv add bookshelf matplotlib
```

Save the following as `plot_emissions.py`.
The region and variable filters leave several possible scenarios.
Inspect the first row’s labels before interpreting the plot.

```python
from bookshelf import Bookshelf
from matplotlib import pyplot as plt

with Bookshelf() as bs:
    book = bs.book("rcmip-emissions", "v5.1.0")
    frame = book["magicc"].as_df(
        filters={"region": "World", "variable": "Emissions|CO2"},
        year_min=1990, year_max=2100,
    )

if frame.empty:
    raise ValueError("Check the region and variable in the release")
print(book.edition, frame.index[0])
frame.iloc[0].plot(title="World CO₂ emissions", xlabel="Year")
plt.tight_layout()
plt.savefig("emissions.png")
```

Run `uv run python plot_emissions.py` and open `emissions.png`.
The horizontal axis is time. The values belong to one series, not an average of the scenarios.
Use the printed edition as the integer `edition=` argument to `bs.book` to repeat the selection later.
For comparisons, follow [Converting and plotting](how-to-guides/convert_and_plot.py).
